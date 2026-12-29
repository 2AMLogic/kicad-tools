#!/usr/bin/env python3
"""Automated DRC violation repair - orchestrates clearance and drill repairs.

This command repairs multiple types of DRC violations:
- clearance_segment_segment: nudge traces via ClearanceRepairer
- clearance_segment_via: nudge traces away from enlarged vias via ClearanceRepairer
- hole_to_hole_clearance (formerly dimension_drill_clearance, #4353): de-duplicate
  or slide vias via DrillClearanceRepairer
- physical_copper_gap same-net slits (#9332): move a via clear of its own pad
  or onto its own track via CopperGapRepairer; rewrite a same-net trace shelf
  at a routed branch (#10367) with a shortcut that keeps the trunk node, the
  far end and the widths
- redundant_copper_covered / _staircase / _detour (``--only redundant-copper``,
  Issue #10667): removes a track hidden under a longer collinear one without
  splitting the covering track, and replaces a staircase or detour with the
  rule's own fewer-bend path; every edit is re-checked on the saved board
  and put back when it leaves a new finding
- sharp_trace_corner where a tap meets the side of a same-net carrier
  (``--only acute-branch``, Issue #10732): rewrites the tap so it meets the
  carrier at a right angle, leaving the carrier and its other taps as they
  are; verified the same way

Success is never self-reported (Issues #6431 / #6434): after the last pass
``fix-drc`` re-checks the output with ``kct check``'s own rule set (the
project's netclasses, the net-class map and the path-dependent rules) and,
when the violations came from kicad-cli or a report file and kicad-cli is
installed, with ``kicad-cli pcb drc --all-track-errors --refill-zones`` under
the input's project rules.  "All violations repaired!" and exit 0 require
both to find 0 errors in the targeted categories; anything left is listed.

Usage:
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --dry-run
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --only clearance
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --only drill-clearance
    kct fix-drc board.kicad_pcb --only copper-gap --dry-run
    kct fix-drc board.kicad_pcb --only redundant-copper
    kct fix-drc board.kicad_pcb --only acute-branch
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --max-passes 3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from kicad_tools.cli.fix_drc_creepage import (
    CreepageVerificationError,
    MaskCreepageAudit,
    add_mask_creepage_args,
)
from kicad_tools.cli.manufacturer_options import normalize_manufacturer_name
from kicad_tools.core.atomic_write import atomic_write_text
from kicad_tools.core.types import Severity
from kicad_tools.drc.mask_trace_angles import MaskTraceAngleError
from kicad_tools.drc.repair_acute_branch import (
    REPAIRED_RULE as ACUTE_BRANCH_RULE,
)
from kicad_tools.drc.repair_acute_branch import (
    AcuteBranchRepairer,
    AcuteBranchResult,
)
from kicad_tools.drc.repair_clearance import ClearanceRepairer, RepairResult
from kicad_tools.drc.repair_copper_gap import (
    CopperGapRepairer,
    CopperGapResult,
    copper_gap_violations,
)
from kicad_tools.drc.repair_drill_clearance import DrillClearanceRepairer, DrillRepairResult
from kicad_tools.drc.repair_mask_copper import (
    PASS_THROUGH_MARGIN_MM,
    MaskCopperRepairer,
    MaskEscapeAction,
    MaskFragmentAction,
    MaskNudgeAction,
    MaskPourReliefAction,
    MaskRepairAction,
    MaskRepairResult,
    MaskUnrepaired,
    finding_key,
    mask_copper_violations,
)
from kicad_tools.drc.repair_redundant_copper import (
    REPAIRED_RULES,
    FindingKey,
    RedundantCopperRepairer,
    RedundantCopperResult,
)
from kicad_tools.drc.report import DRCReport
from kicad_tools.drc.violation import DRCViolation, ViolationType
from kicad_tools.manufacturers import get_all_manufacturer_names, get_profile
from kicad_tools.manufacturers.base import DesignRules
from kicad_tools.transaction import board_transaction
from kicad_tools.validate.mask_copper import default_request_for_manufacturer

if TYPE_CHECKING:
    from kicad_tools.validate.mask_copper import MaskCopperAssessment

# Topology advisories that are deliberately excluded from the pure-Python
# DRC fallback report (issue #4680).
#
# ``fix-drc`` repairs *metric* violations: it nudges copper until a
# measured distance clears a required minimum.  Every violation it
# reports therefore carries a ``required_value_mm`` / ``actual_value_mm``
# pair, which the repairers and the ``--verify`` before/after delta both
# read (and ``tests/test_fix_drc_cmd.py`` pins as a contract).
#
# ``track_dangling`` is purely topological -- a free track end has no
# numeric requirement to compare against (its ``required_value`` is
# ``None`` by construction), and no nudge can repair it: the fix is to
# route the stub somewhere or delete it, which is a routing decision,
# not a clearance repair.  Including such findings would (a) break the
# values contract and (b) make ``fix-drc`` exit 2 with "non-repairable
# violations detected" on any board carrying a pre-existing stub, even
# when there is nothing for it to do.  ``kct check`` remains the place
# these advisories surface.
#
# ``via_dangling`` does carry numeric values (bonded layers vs. the
# 2-layer minimum) but is unrepairable for the same reason, so it is
# excluded on the same grounds rather than on the values technicality.
#
# ``isolated_copper`` (#4680, second slice) is likewise topological: an
# orphaned zone-fill island has no ``required_value`` and no clearance
# nudge can connect it -- the fix is a routing/zone decision (stitch it,
# re-fill, or accept the island).  Same exclusion, same rationale.
#
# ``physical_copper_gap_incomplete`` (Issue #9590 review: the fab-view pass
# now runs through ``build_check_rule_set``) is a declaration gap, not a
# copper defect: the board's stackup has no DFM entry / declared copper
# weight, so the gap bands or pad mask-bridge severity are unknown.  It is
# info severity, carries no location and no values, and no clearance nudge
# can repair it -- the fix is to declare the stackup (or pass ``--copper``),
# which is an operator decision.  ``kct check`` remains where it surfaces.
_UNREPAIRABLE_TOPOLOGY_RULE_IDS = frozenset(
    {"track_dangling", "via_dangling", "isolated_copper", "physical_copper_gap_incomplete"}
)

# Violation types fix-drc targets, per ``--only`` category.
# kicad-cli reports every copper pair as plain ``clearance``; ``kct check``
# names the pair kind, so both track/track and via/via are listed here too --
# otherwise a pair detected by one engine would read as "non-targeted" when
# re-checked by the other (Issue #6431).
_CLEARANCE_TYPES = (
    ViolationType.CLEARANCE,
    ViolationType.CLEARANCE_SEGMENT_VIA,
    ViolationType.CLEARANCE_PAD_SEGMENT,
    ViolationType.CLEARANCE_PAD_VIA,
    ViolationType.CLEARANCE_SEGMENT_SEGMENT,
    ViolationType.CLEARANCE_VIA_VIA,
)
_DRILL_TYPES = (ViolationType.DRILL_CLEARANCE, ViolationType.HOLE_NEAR_HOLE)

# Detection engines (Issue #6431).
ENGINE_KICAD_CLI = "kicad-cli"
ENGINE_KCT_CHECK = "kct-check"


# A completed assessment with no repairable moves uses exit 1.
_MASK_ASSESSMENT_FAILED = 4


class _MaskBatchRejected(RuntimeError):
    """A measured regression disqualifies the verified batch of copper moves."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class _MaskAssessmentFailed(RuntimeError):
    """The guarded repair could not assess the board it would publish."""


def _guard_mask(args: argparse.Namespace) -> bool:
    return args.only == "mask-copper" and bool(getattr(args, "no_new_warnings", False))


def _mask_assessment_missing(report: DRCReport | None, *, require_coverage: bool = True) -> bool:
    if report is None:
        return True
    if require_coverage and (
        not report.mask_copper_assessments
        or any(a.coverage != "complete" for a in report.mask_copper_assessments)
    ):
        return True
    return any(v.type == ViolationType.MASK_TO_COPPER_INCOMPLETE for v in report.violations)


def _mask_in_scope(args: argparse.Namespace) -> bool:
    """Whether re-checks must engage ``mask_to_copper`` (Issue #9334).

    True for ``--only mask-copper``, and once a run's detection report carried
    mask findings (``_execute_repair`` records that on ``args``).  Also for
    ``--only redundant-copper`` and ``--only acute-branch``: their veto puts
    back an edit that leaves a new mask warning (Issues #10667 / #10732).
    """
    return args.only in ("mask-copper", "redundant-copper", "acute-branch") or bool(
        getattr(args, "mask_findings_seen", False)
    )


def _mask_kwargs(args: argparse.Namespace) -> dict:
    """``_run_python_drc`` keyword for the mask assessment, only when in scope."""
    if not _mask_in_scope(args):
        return {}
    if getattr(args, "no_new_warnings", False):
        return {"mask_copper": True, "guard_warnings": True}
    return {"mask_copper": True}


def _copper_gap_in_scope(args: argparse.Namespace) -> bool:
    """Whether re-checks must severity-grade ``physical_copper_gap`` (#9332).

    ``build_check_rule_set`` leaves ``fab_view_gap_policy`` unset (the checker
    then fails closed to an ``info`` incomplete finding), because fix-drc's
    re-checks only need the gap pass when gap findings are in scope -- exactly
    the mask precedent (#9334).  True for ``--only copper-gap``, and once a
    run's detection report carried same-net gap findings.  Also for
    ``--only redundant-copper`` (Issue #10667): a rewritten path may open a
    slit the rule's oracle does not model.  Also for ``--only acute-branch``
    (Issue #10732), for the same reason.
    """
    return args.only in ("copper-gap", "redundant-copper", "acute-branch") or bool(
        getattr(args, "copper_gap_findings_seen", False)
    )


def _copper_gap_kwargs(args: argparse.Namespace) -> dict:
    """``_run_python_drc`` keyword for the fab-view gap pass, when in scope."""
    return {"copper_gap": True} if _copper_gap_in_scope(args) else {}


def _targeted_mask(report: DRCReport, only: str | None) -> list:
    """Error-severity ``mask_to_copper`` findings that fix-drc may repair (#9334).

    Only ``kct check``'s engine emits them (kicad-cli has no such rule), so they
    are present when the report is ``kct check`` JSON or the pure-Python
    engine produced it.
    """
    if only not in (None, "mask-copper"):
        return []
    return mask_copper_violations(report.violations)


def _targeted_copper_gap(report: DRCReport, only: str | None) -> list:
    """Error-severity same-net ``physical_copper_gap`` findings (#9332).

    Like the mask findings, only ``kct check``'s engine emits them, so they
    are present when the report is ``kct check`` JSON or the pure-Python
    engine produced it; a kicad-cli detection run simply carries none.
    """
    if only not in (None, "copper-gap"):
        return []
    return copper_gap_violations(report.violations)


def _targeted_redundant_copper(report: DRCReport, only: str | None) -> list:
    """The ``redundant_copper`` warnings fix-drc may rewrite (#10667).

    Only ``--only redundant-copper`` targets them: they are warnings, and
    the default run keeps to the error-severity repairs above.
    """
    if only != "redundant-copper":
        return []
    return [v for v in report.violations if v.type_str in REPAIRED_RULES]


def _targeted_acute_branch(report: DRCReport, only: str | None) -> list:
    """The ``sharp_trace_corner`` warnings fix-drc may rewrite (#10732).

    Only ``--only acute-branch`` targets them: they are warnings, and the
    default run keeps to the error-severity repairs.  The repairer re-reads
    the findings from the board (one per tap); this sizes the run.
    """
    if only != "acute-branch":
        return []
    return [v for v in report.violations if v.type_str == ACUTE_BRANCH_RULE]


#: Warnings an acute-branch edit may not leave behind (Issue #10732).  The
#: repairer's own gates see the acute corner at every new vertex; a new
#: ``redundant_copper_*`` warning is the trade the strict factory check would
#: count next, and the rest are what only the saved board can show.
_ACUTE_GUARDED_WARNINGS = frozenset({"track_dangling", "via_dangling", "physical_copper_gap"})


def _blocks_acute_edit(v: DRCViolation, args: argparse.Namespace) -> bool:
    """Whether a new finding vetoes an acute-branch edit."""
    if v.type_str == ACUTE_BRANCH_RULE:
        return False  # the plan's own account of what it cleared
    if v.is_error:
        return True
    if v.severity != Severity.WARNING or v.waived:
        return False
    return (
        bool(getattr(args, "no_new_warnings", False))
        or v.type_str in _ACUTE_GUARDED_WARNINGS
        or v.type_str.startswith("redundant_copper_")
    )


#: Warnings a redundant-copper edit may not leave behind (Issue #10667).  The
#: rule's own gates cover clearance, mask zones and acute corners on the
#: proposed copper; these are what only the saved board can show -- a
#: neighbouring end kicad-cli reports dangling, a slit the oracle does not
#: model, the acute corner a trim at a junction exposes.  A new
#: ``mask_to_copper`` *warning* is not in the set: like the mask repair
#: itself, that is ``--no-new-warnings``'s call (Board 03's USB_D+ B.Cu
#: staircase has no path clear of the warning band beside J1's pads).
_REDUNDANT_GUARDED_WARNINGS = frozenset(
    {
        "sharp_trace_corner",
        "track_dangling",
        "via_dangling",
        "physical_copper_gap",
    }
)


def _blocks_redundant_edit(v: DRCViolation, args: argparse.Namespace) -> bool:
    """Whether a new finding vetoes a redundant-copper edit."""
    if v.type_str in REPAIRED_RULES:
        return False  # the plan's own account of what it cleared
    if v.is_error:
        return True
    if v.severity != Severity.WARNING or v.waived:
        return False
    return (
        bool(getattr(args, "no_new_warnings", False)) or v.type_str in _REDUNDANT_GUARDED_WARNINGS
    )


def _targeted(report: DRCReport, only: str | None) -> tuple[list, list]:
    """``(clearance, drill)`` violations of ``report`` that fix-drc repairs."""
    clearance = (
        [v for vtype in _CLEARANCE_TYPES for v in report.by_type(vtype)]
        if only in (None, "clearance")
        else []
    )
    drill = (
        [v for vtype in _DRILL_TYPES for v in report.by_type(vtype)]
        if only in (None, "drill-clearance")
        else []
    )
    return clearance, drill


@dataclass
class EngineRecheck:
    """One engine's verdict on the repaired board (Issue #6431)."""

    engine: str
    ran: bool
    targeted_errors: list[DRCViolation] = field(default_factory=list)
    other_errors: int = 0
    note: str = ""
    #: Targeted findings that are warnings (``--only redundant-copper``).
    targeted_warnings: list[DRCViolation] = field(default_factory=list)


@dataclass
class Recheck:
    """The authoritative post-repair re-check, one entry per engine."""

    engines: list[EngineRecheck] = field(default_factory=list)

    @property
    def ran(self) -> bool:
        return any(e.ran for e in self.engines)

    @property
    def remaining(self) -> int:
        """Targeted findings left, by the strictest engine that ran."""
        return max(
            (len(e.targeted_errors) + len(e.targeted_warnings) for e in self.engines if e.ran),
            default=0,
        )

    @property
    def other_errors(self) -> int:
        """Non-targeted errors left, by the strictest engine that ran."""
        return max((e.other_errors for e in self.engines if e.ran), default=0)

    @property
    def clean(self) -> bool:
        return self.ran and self.remaining == 0


@dataclass
class PassResult:
    """Statistics for a single repair pass."""

    pass_number: int
    violations_before: int
    repaired: int
    clearance_result: RepairResult
    drill_result: DrillRepairResult
    non_targeted_count: int = 0
    mask_result: MaskRepairResult = field(default_factory=MaskRepairResult)
    copper_result: CopperGapResult = field(default_factory=CopperGapResult)
    redundant_result: RedundantCopperResult = field(default_factory=RedundantCopperResult)
    acute_result: AcuteBranchResult = field(default_factory=AcuteBranchResult)
    connectivity_before: int | None = None
    connectivity_after: int | None = None
    connectivity_rolled_back: bool = False
    # Per-nudge granular rollback metadata (issue #2851):
    #   * ``reverted_uuids`` holds the UUIDs of nudges/actions that were
    #     individually reverted (subset of all applied work this pass).
    #   * ``connectivity_partial_rollback`` is ``True`` when only a
    #     proper subset of nudges was reverted; ``connectivity_rolled_back``
    #     remains the flag for a *full* rollback so existing consumers
    #     (text rendering, JSON ``rolled_back`` field, exit code 3) keep
    #     their semantics.
    reverted_uuids: tuple[str, ...] = ()
    connectivity_partial_rollback: bool = False

    @property
    def violations_after(self) -> int:
        """Number of violations remaining after this pass."""
        return self.violations_before - self.repaired

    @property
    def converged(self) -> bool:
        """Whether this pass made no progress."""
        return self.repaired == 0


def main(argv: list[str] | None = None) -> int:
    """Main entry point for fix-drc command."""
    parser = argparse.ArgumentParser(
        prog="kicad-tools fix-drc",
        description="Automated DRC violation repair",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Repair all DRC violations
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt

    # Preview changes without modifying the PCB
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --dry-run

    # Only fix clearance violations
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --only clearance

    # Only fix drill clearance violations
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --only drill-clearance

    # Only re-centre tracks that enter their own pad off-centre (mask_to_copper)
    kct fix-drc board.kicad_pcb --only mask-copper --dry-run

    # Only move vias that sit too close to their own pad/track (same-net slits)
    kct fix-drc board.kicad_pcb --only copper-gap --dry-run

    # Only remove hidden tracks and rewrite staircases / detours (redundant_copper)
    kct fix-drc board.kicad_pcb --only redundant-copper --dry-run

    # Only re-route taps that meet a same-net carrier at an acute angle (sharp_trace_corner)
    kct fix-drc board.kicad_pcb --only acute-branch --dry-run

    # Run up to 3 iterative repair passes
    kct fix-drc board.kicad_pcb --drc-report board-drc.rpt --max-passes 3
        """,
    )
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "--drc-report",
        help="Path to existing DRC report (.rpt or .json). If not provided, requires kicad-cli.",
    )
    parser.add_argument(
        "--mfr",
        "-m",
        type=normalize_manufacturer_name,
        choices=get_all_manufacturer_names(),
        default="jlcpcb",
        help=(
            "Target manufacturer for design rules (default: jlcpcb). "
            "Only used when fix-drc generates a DRC report internally "
            "(no --drc-report given, or with --verify); ignored when "
            "--drc-report is supplied since clearances come from the report."
        ),
    )
    parser.add_argument(
        "--layers",
        "-l",
        type=int,
        default=None,
        help=(
            "Number of PCB layers used to derive clearance rules "
            "(default: the board's copper-layer count, as in kct check)."
        ),
    )
    parser.add_argument(
        "--max-displacement",
        type=float,
        default=0.5,
        help="Maximum nudge/slide distance in mm (default: 0.5)",
    )
    parser.add_argument(
        "--margin",
        type=float,
        help="Extra clearance beyond minimum in mm (default 0.02 for mask copper, 0.01 otherwise)",
    )
    parser.add_argument(
        "--only",
        choices=[
            "clearance",
            "drill-clearance",
            "mask-copper",
            "copper-gap",
            "redundant-copper",
            "acute-branch",
        ],
        help=(
            "Only fix a specific violation type. 'mask-copper' re-centres a "
            "track that enters its own pad off-centre, nudges a same-net "
            "pass-through clear of its own pad's opening, removes a redundant "
            "edge fragment and widens a pad's own-pour relief past the band "
            "the rule examines (mask_to_copper); it is "
            "detected with kct check's rules, not kicad-cli, and is also part "
            "of the default set when the report carries such findings. "
            "'copper-gap' moves a via that sits too close to its own pad or "
            "track and rewrites a short same-net trace shelf at a routed "
            "branch (same-net physical_copper_gap slits), also detected with "
            "kct check's rules and part of the default set. "
            "'redundant-copper' removes a track hidden under a longer "
            "collinear one and replaces a staircase or detour with the "
            "redundant_copper rule's own fewer-bend path (kct check's rules; "
            "findings are warnings, so only --only targets them); each edit "
            "is re-checked on the saved board and put back when it leaves a "
            "new error or a new sharp_trace_corner / track_dangling / "
            "physical_copper_gap warning (any new warning with "
            "--no-new-warnings). "
            "'acute-branch' re-routes a tap that meets the side of a same-net "
            "carrier at an acute angle so it meets it at a right angle, "
            "keeping the carrier, its other taps and the tap's width, net and "
            "layer (sharp_trace_corner; kct check's rules, findings are "
            "warnings); each edit is re-checked on the saved board and put "
            "back when it leaves a new error, a new redundant_copper warning "
            "or a new track_dangling / via_dangling / physical_copper_gap "
            "warning (any new warning with --no-new-warnings)."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output file path (default: overwrite input)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying files",
    )
    parser.add_argument(
        "--max-passes",
        type=int,
        default=1,
        help=(
            "Maximum number of detect-repair cycles (default: 1). "
            "Each pass re-runs DRC detection on the modified PCB. "
            "Iteration stops early when no violations are repaired in a pass."
        ),
    )
    parser.add_argument(
        "--local-reroute",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Attempt local A* rerouting for infeasible violations "
            "(segments with both endpoints at vias). On by default; "
            "use --no-local-reroute to disable."
        ),
    )
    parser.add_argument(
        "--format",
        choices=["text", "json", "summary"],
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--no-connectivity-check",
        action="store_true",
        help=(
            "Skip post-pass connectivity check and rollback. "
            "Use for boards with no footprints where connectivity is meaningless."
        ),
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help=(
            "Run kct check's rule set before and after repair and report "
            "a before/after violation delta (the after-repair run is the "
            "same re-check that gates the exit code)."
        ),
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress output (for scripting)",
    )
    parser.add_argument(
        "--no-new-warnings",
        action="store_true",
        help=(
            "With --only mask-copper, compare the saved board with the pre-edit "
            "board and revert moves that introduce errors or warnings. An error "
            "may improve to a warning. Exit 4 means the mask assessment failed. "
            "With --only redundant-copper, also put back an edit that leaves any "
            "new warning, not only a sharp_trace_corner / dangling / "
            "physical_copper_gap one; with --only acute-branch, not only a "
            "redundant_copper / dangling / physical_copper_gap one."
        ),
    )
    parser.add_argument(
        "--transactional",
        action="store_true",
        help=(
            "Snapshot the output file before repairing and roll it back "
            "byte-identical if the run fails (exception, Ctrl-C, no-progress "
            "exit 1, connectivity-rollback exit 3, or failed mask assessment "
            "exit 4); the failed attempt is "
            "preserved as a <file>.failed-<timestamp> sidecar. Exit 2 "
            "(partial repair) keeps the applied repairs."
        ),
    )

    add_mask_creepage_args(parser)
    args = parser.parse_args(argv)
    try:
        args.creepage = MaskCreepageAudit(args) if args.voltage_map else None
    except ValueError as error:
        parser.error(str(error))
    if args.margin is not None and (not math.isfinite(args.margin) or args.margin < 0):
        parser.error("--margin must be a finite, nonnegative distance")
    args.mask_margin = PASS_THROUGH_MARGIN_MM if args.margin is None else args.margin
    if args.margin is None:
        args.margin = 0.01

    # Validate input file
    pcb_path = Path(args.pcb)
    if not pcb_path.exists():
        print(f"Error: PCB file not found: {pcb_path}", file=sys.stderr)
        return _MASK_ASSESSMENT_FAILED if _guard_mask(args) else 1

    if pcb_path.suffix.lower() != ".kicad_pcb":
        print(f"Error: Expected .kicad_pcb file, got: {pcb_path.suffix}", file=sys.stderr)
        return _MASK_ASSESSMENT_FAILED if _guard_mask(args) else 1

    # Validate max_passes
    if args.max_passes < 1:
        print("Error: --max-passes must be at least 1", file=sys.stderr)
        return 1

    # Issue #6431: --layers defaults to the board's copper-layer count, as in
    # ``kct check``; an explicit flag still wins.
    if args.layers is None:
        args.layers = _board_layer_count(pcb_path)

    if _guard_mask(args):
        args.mfr = get_profile(args.mfr).id
        request = default_request_for_manufacturer(args.mfr)
        if request is None or request.policy is None:
            print(f"Error: no mask assessment policy for {args.mfr}", file=sys.stderr)
            return _MASK_ASSESSMENT_FAILED

    # Get initial DRC report (detection only -- does not mutate the board).
    # ``mask-copper`` and ``copper-gap`` findings only exist in ``kct check``'s
    # rule set (kicad-cli has neither rule), so without a supplied report the
    # detection run is forced onto the pure-Python engine (#9334 / #9332).
    if (
        args.only in ("mask-copper", "copper-gap", "redundant-copper", "acute-branch")
        and not args.drc_report
    ):
        # Issues #10667 / #10732: the redundant-copper and acute-branch vetoes
        # compare warnings, so their detection runs keep the topology
        # advisories too.
        detection = dict(_mask_kwargs(args))
        if args.only in ("redundant-copper", "acute-branch"):
            detection["guard_warnings"] = True
        report = _run_python_drc(
            pcb_path,
            manufacturer=args.mfr,
            layers=args.layers,
            project_pcb_path=pcb_path,
            **detection,
            **_copper_gap_kwargs(args),
        )
        args.engine = ENGINE_KCT_CHECK
    else:
        report = _get_drc_report(
            args.drc_report, pcb_path, manufacturer=args.mfr, layers=args.layers
        )
        args.engine = _detection_engine(args.drc_report)
    if _guard_mask(args) and _mask_assessment_missing(report):
        print("Error: could not complete the initial mask assessment", file=sys.stderr)
        return _MASK_ASSESSMENT_FAILED
    if report is None:
        return 1

    # Determine output path used for saving
    output_path = Path(args.output) if args.output else pcb_path

    stage_output = args.creepage or (args.dry_run and _guard_mask(args))
    run_repair = _staged_repair if stage_output else _execute_repair

    # --transactional (issue #4541): wrap the whole multi-pass run in a
    # file-scoped snapshot/rollback transaction.  Exceptions and Ctrl-C roll
    # back via the context manager; the exit-code failure paths (1 = no
    # progress / error, 3 = connectivity rollback) roll back explicitly.
    # Exit 2 (partial repair) keeps the applied repairs -- boards with
    # non-repairable violations (silkscreen, edge clearance, ...) can never
    # reach exit 0, so treating 2 as failure would discard valid repairs on
    # nearly every real board.  The per-pass connectivity snapshot machinery
    # inside _execute_repair is unchanged; it serves semantic regression
    # rollback mid-run, while this transaction provides whole-command
    # failure safety.
    try:
        if not args.transactional:
            return run_repair(args, pcb_path, output_path, report)
        with board_transaction(output_path) as txn:
            exit_code = run_repair(args, pcb_path, output_path, report)
            if exit_code in (1, 3):
                txn.rollback()
                for line in txn.report_lines():
                    print(line, file=sys.stderr)
            return exit_code
    except _MaskAssessmentFailed as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return _MASK_ASSESSMENT_FAILED


def _staged_repair(
    args: argparse.Namespace, pcb_path: Path, output_path: Path, report: DRCReport
) -> int:
    """Evaluate private copper for a guarded preview or an audited repair."""
    from kicad_tools.creepage.output_audit import publish_board, staged_board

    try:
        with staged_board(pcb_path, output_path, in_destination_dir=not args.dry_run) as candidate:
            if _guard_mask(args):
                _stage_reinforcement_record(output_path, candidate)
            code = _execute_repair(args, pcb_path, candidate, report)
            # A later no-progress pass (exit 1) can follow earlier verified
            # edits. Preserve the command's ordinary partial-repair behaviour.
            if candidate.exists() and not args.dry_run and code != 3:
                publish_board(candidate, output_path)
            return code
    except CreepageVerificationError as error:
        audit: MaskCreepageAudit = args.creepage
        if not args.quiet:
            if args.format == "json":
                print(
                    json.dumps(
                        {
                            "dry_run": args.dry_run,
                            "total_repaired": 0,
                            "error": str(error),
                            "creepage": audit.report(),
                        }
                    )
                )
            else:
                audit.print_findings()
                print(f"Repair discarded: {error}", file=sys.stderr)
        return 1


def _run_result_board(pass_results: list[PassResult], output_path: Path, pcb_path: Path) -> Path:
    """The PCB holding this run's result.

    An ``--output`` file left by an earlier run is not this run's result: it only
    counts once a pass of this run repaired (and so saved) something.
    """
    if output_path != pcb_path and not any(p.repaired for p in pass_results):
        return pcb_path
    return output_path if output_path.exists() else pcb_path


def _refill_mixed_candidate(candidate: Path, pcb_path: Path) -> None:
    """Non-mask edits after the last mask pass may have invalidated its fills."""
    from kicad_tools.cli.runner import run_refill_zones
    from kicad_tools.schema.pcb import PCB

    if any(zone.keepout is None for zone in PCB.load(candidate).zones):
        with _with_project_rules(candidate, pcb_path, private=True) as staged:
            refill = run_refill_zones(staged, require_save=True)
            if not refill.success:
                raise CreepageVerificationError(f"Final zone refill failed: {refill.stderr}")
            shutil.copyfile(staged, candidate)


def _board_layer_count(pcb_path: Path) -> int:
    """Copper-layer count of a board, 2 when it cannot be read."""
    try:
        from kicad_tools.schema.pcb import PCB

        detected = len(PCB.load(pcb_path).copper_layers)
    except Exception:  # noqa: BLE001 - unreadable board: the loaders report it
        return 2
    return detected if detected > 0 else 2


def _kicad_cli_path() -> Path | None:
    """The kicad-cli binary, or ``None`` (separate so tests can pin it)."""
    try:
        from kicad_tools.cli.runner import find_kicad_cli

        found = find_kicad_cli()
    except ImportError:
        return None
    return Path(found) if found else None


def _detection_engine(drc_report_path: str | None) -> str:
    """Which engine produced (or will re-produce) the targeted violations.

    A supplied report is sniffed: ``kct check`` JSON names the kct-check
    engine, anything else (kicad-cli text or JSON) the kicad-cli engine.
    Without a report, kicad-cli runs when installed, else ``kct check``.
    """
    if drc_report_path:
        try:
            content = Path(drc_report_path).read_text()
            if content.lstrip().startswith("{"):
                data = json.loads(content)
                if isinstance(data, dict) and ("summary" in data or "manufacturer" in data):
                    return ENGINE_KCT_CHECK
        except (OSError, ValueError):
            pass
        return ENGINE_KICAD_CLI
    return ENGINE_KICAD_CLI if _kicad_cli_path() is not None else ENGINE_KCT_CHECK


def _stage_reinforcement_record(board: Path, candidate: Path) -> None:
    """Mirror the record the mask checker will find beside the result board."""
    from kicad_tools.pcb.reinforcement_sidecar import sidecar_path

    record = sidecar_path(board)
    if record.is_file():
        shutil.copyfile(record, sidecar_path(candidate))


@contextmanager
def _with_project_rules(
    board: Path,
    project_pcb_path: Path,
    *,
    private: bool = False,
    reinforcement_board: Path | None = None,
) -> Iterator[Path]:
    """Yield a path to ``board``'s copper that sits next to the project's rules.

    kicad-cli reads ``<stem>.kicad_pro`` / ``.kicad_dru`` next to the board it
    is given, so a repaired copy written with ``--output`` would otherwise be
    checked against KiCad's defaults (Issue #6431).  When the board is not
    the project board itself it is copied, with the project's sidecars, into a
    private temporary directory; nothing is written next to the user's files.
    """
    if not private and board.resolve() == project_pcb_path.resolve():
        yield board
        return
    with tempfile.TemporaryDirectory(prefix="kct-fix-drc-") as tmp:
        staged = Path(tmp) / project_pcb_path.name
        shutil.copyfile(board, staged)
        for suffix in (".kicad_pro", ".kicad_dru", ".kicad_prl"):
            sidecar = project_pcb_path.with_suffix(suffix)
            if sidecar.is_file():
                shutil.copyfile(sidecar, staged.with_suffix(suffix))
        if private:
            # Native DRC also resolves project libraries and included rules relative
            # to the PCB. Keep writable board/project state private to this pass.
            from kicad_tools.cli.runner import _link_or_copy
            from kicad_tools.pcb.reinforcement_sidecar import sidecar_path

            if reinforcement_board is not None:
                _stage_reinforcement_record(reinforcement_board, staged)
            for sibling in project_pcb_path.resolve().parent.iterdir():
                target = staged.parent / sibling.name
                if reinforcement_board is not None and target == sidecar_path(staged):
                    continue
                if sibling.name.startswith(".") or target.exists() or target.is_symlink():
                    continue
                if sibling.suffix not in {".kicad_pcb", ".kicad_pro", ".kicad_prl"}:
                    _link_or_copy(sibling, target)
        yield staged


# kicad-cli reports keyed by the bytes of the board and its project rules: a
# board the last pass left untouched is not checked a second time by the final
# re-check (each run refills zones and costs seconds on a real board).
_KICAD_CLI_REPORTS: dict[str, DRCReport] = {}


def _kicad_cli_cache_key(board: Path, project_pcb_path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        digest.update(board.read_bytes())
        for suffix in (".kicad_pro", ".kicad_dru"):
            sidecar = project_pcb_path.with_suffix(suffix)
            digest.update(sidecar.read_bytes() if sidecar.is_file() else b"-")
    except OSError:
        return None
    return digest.hexdigest()


def _run_kicad_cli_drc(board: Path, project_pcb_path: Path) -> DRCReport | None:
    """kicad-cli DRC with the fleet's gate flags, under the project's rules.

    An identical board under identical rules reuses the previous report of
    this run instead of invoking kicad-cli again.
    """
    from kicad_tools.cli.runner import run_drc

    kicad_cli = _kicad_cli_path()
    if kicad_cli is None:
        return None
    key = _kicad_cli_cache_key(board, project_pcb_path)
    if key is not None and key in _KICAD_CLI_REPORTS:
        return _KICAD_CLI_REPORTS[key]
    with _with_project_rules(board, project_pcb_path) as staged:
        drc_result = run_drc(
            staged,
            kicad_cli=kicad_cli,
            all_track_errors=True,
            refill_zones=True,
        )
        if not drc_result.success or drc_result.output_path is None:
            print(f"Error running DRC: {drc_result.stderr}", file=sys.stderr)
            return None
        try:
            loaded = DRCReport.load(drc_result.output_path)
        finally:
            drc_result.output_path.unlink(missing_ok=True)
    if key is not None:
        _KICAD_CLI_REPORTS[key] = loaded
    return loaded


def _detect(board: Path, project_pcb_path: Path, args: argparse.Namespace) -> DRCReport | None:
    """Re-detect violations between passes with the initial detection's engine."""
    if args.engine == ENGINE_KICAD_CLI and _kicad_cli_path() is not None:
        return _run_kicad_cli_drc(board, project_pcb_path)
    return _run_python_drc(
        board,
        manufacturer=args.mfr,
        layers=args.layers,
        project_pcb_path=project_pcb_path,
        **_mask_kwargs(args),
        **_copper_gap_kwargs(args),
    )


def _final_recheck(
    output_path: Path,
    project_pcb_path: Path,
    args: argparse.Namespace,
) -> Recheck:
    """Re-check the repaired board: ``kct check``'s rules, plus kicad-cli.

    The ``kct check`` rule set always runs (in-process).  kicad-cli runs too
    when the violations came from it (or from a report file) and it is
    installed.  Only error-severity findings count.
    """
    recheck = Recheck()

    python_report = _run_python_drc(
        output_path,
        manufacturer=args.mfr,
        layers=args.layers,
        project_pcb_path=project_pcb_path,
        **_mask_kwargs(args),
        **_copper_gap_kwargs(args),
    )
    if _guard_mask(args) and _mask_assessment_missing(python_report):
        raise _MaskAssessmentFailed("could not complete the final mask assessment")
    recheck.engines.append(_engine_verdict(ENGINE_KCT_CHECK, python_report, args.only))

    if args.engine == ENGINE_KICAD_CLI:
        if _kicad_cli_path() is None:
            recheck.engines.append(
                EngineRecheck(
                    engine=ENGINE_KICAD_CLI,
                    ran=False,
                    note="kicad-cli not installed; only kct check's rules re-checked",
                )
            )
        else:
            cli_report = _run_kicad_cli_drc(output_path, project_pcb_path)
            recheck.engines.append(_engine_verdict(ENGINE_KICAD_CLI, cli_report, args.only))
    return recheck


def _engine_verdict(engine: str, report: DRCReport | None, only: str | None) -> EngineRecheck:
    if report is None:
        return EngineRecheck(engine=engine, ran=False, note="re-check failed to run")
    clearance, drill = _targeted(report, only)
    targeted = [
        v
        for v in clearance
        + drill
        + _targeted_mask(report, only)
        + _targeted_copper_gap(report, only)
        if v.is_error
    ]
    targeted_ids = {id(v) for v in targeted}
    other = sum(1 for v in report.violations if v.is_error and id(v) not in targeted_ids)
    warnings = [v for v in _targeted_redundant_copper(report, only) if not v.is_error]
    warnings += [v for v in _targeted_acute_branch(report, only) if not v.is_error]
    return EngineRecheck(
        engine=engine,
        ran=True,
        targeted_errors=targeted,
        other_errors=other,
        targeted_warnings=warnings,
    )


def _execute_repair(
    args: argparse.Namespace,
    pcb_path: Path,
    output_path: Path,
    report: DRCReport,
) -> int:
    """Run the multi-pass repair loop and return the command exit code.

    Split out of :func:`main` so ``--transactional`` can wrap the whole
    mutation in a :func:`kicad_tools.transaction.board_transaction`
    (issue #4541) without duplicating the pass logic.
    """
    _KICAD_CLI_REPORTS.clear()
    if not hasattr(args, "engine"):
        args.engine = _detection_engine(getattr(args, "drc_report", None))
    if getattr(args, "layers", None) is None:
        args.layers = _board_layer_count(pcb_path)

    # Issue #9332: once the detection report carries same-net gap findings,
    # every re-check of this run must severity-grade them (the kwarg below
    # mirrors the mask precedent), including the --verify before-snapshot.
    if _targeted_copper_gap(report, args.only):
        args.copper_gap_findings_seen = True

    # Effective max passes: dry-run forces single pass since no geometry changes
    preview = args.dry_run
    effective_max_passes = 1 if preview else args.max_passes
    audit: MaskCreepageAudit | None = getattr(args, "creepage", None)
    original = pcb_path.read_text() if audit else ""
    if audit:
        audit.compare(original, original, "input")
    if preview and (audit or _guard_mask(args)):
        # Grade actual geometry in the private output even for a preview.
        args = argparse.Namespace(**vars(args))
        args.dry_run = False

    # Human-readable side reports (--verify) go to stderr under --format json
    # so stdout carries only the JSON document (issue #5938).
    human_out = sys.stderr if args.format == "json" else sys.stdout

    # --verify: snapshot violation counts with kct check's rule set before repair
    verify_before: DRCReport | None = None
    if args.verify:
        verify_before = _run_python_drc(
            pcb_path,
            manufacturer=args.mfr,
            layers=args.layers,
            project_pcb_path=pcb_path,
            **_copper_gap_kwargs(args),
        )
        if verify_before is not None and not args.quiet:
            print(
                f"[verify] Before repair: {len(verify_before.violations)} "
                f"violation(s) via pure-Python DRC (kct check rule set)",
                file=human_out,
            )

    pass_results: list[PassResult] = []
    do_connectivity_check = not args.dry_run and not args.no_connectivity_check
    connectivity_rollback_occurred = False
    # Issue #9331: the pre-edit report and pass-1 targets, kept so the
    # invalidated-waiver report can diff waiver matching across the edit.
    initial_report = report
    first_pass_targets: tuple[list, ...] | None = None
    # fix-drc overwrites its input when --output is not given, so the
    # pre-edit geometry must be captured before the first repair pass.
    waiver_before_board = _waiver_report_before_board(pcb_path)

    # Active manufacturer design rules -- forwarded to the drill-clearance
    # repairer so every via slide is re-validated against the shared clearance
    # engine before it is applied (issue #4408).  Best-effort: if the profile
    # cannot be resolved we fall back to the legacy unchecked-slide behaviour.
    drill_design_rules: DesignRules | None = None
    try:
        drill_design_rules = get_profile(args.mfr).get_design_rules(args.layers)
    except Exception:
        drill_design_rules = None

    for pass_num in range(1, effective_max_passes + 1):
        clearance_violations, drill_violations = _targeted(report, args.only)
        copper_violations = _targeted_copper_gap(report, args.only)
        if first_pass_targets is None:
            first_pass_targets = (clearance_violations, drill_violations, copper_violations)

        mask_violations = _targeted_mask(report, args.only)
        if mask_violations:
            args.mask_findings_seen = True
        redundant_violations = _targeted_redundant_copper(report, args.only)
        acute_violations = _targeted_acute_branch(report, args.only)

        total_targeted = (
            len(clearance_violations)
            + len(drill_violations)
            + len(mask_violations)
            + len(copper_violations)
            + len(redundant_violations)
            + len(acute_violations)
        )
        total_all = len(report.violations)
        non_targeted_count = total_all - total_targeted

        if total_targeted == 0:
            if pass_num == 1:
                if not args.quiet and args.format == "json":
                    # Issue #5938: the nothing-to-repair outcome is still a
                    # JSON document under --format json, never prose.
                    _print_json(
                        [
                            PassResult(
                                pass_number=1,
                                violations_before=0,
                                repaired=0,
                                clearance_result=RepairResult(),
                                drill_result=DrillRepairResult(),
                                non_targeted_count=non_targeted_count,
                            )
                        ],
                        preview,
                        args.max_displacement,
                        args.max_passes,
                        creepage=audit,
                    )
                if non_targeted_count > 0:
                    # No repairable violations, but non-targeted violations exist
                    if not args.quiet and args.format != "json":
                        print(
                            f"No repairable violations found, but {non_targeted_count} "
                            f"non-repairable violation(s) detected "
                            f"(edge clearance, dimension, silkscreen, etc.)."
                        )
                    return 2
                # No violations at all on first pass
                if not args.quiet and args.format != "json":
                    print("No targeted violations found. Nothing to repair.")
                return 0
            else:
                # All violations resolved by previous passes
                break

        if not args.quiet and args.format == "text" and pass_num == 1:
            # Engine-label the detection total so it cannot be read as a
            # contradiction next to the pure-Python --verify counts.
            print(f"Found {total_targeted} targeted violation(s) ({args.engine} engine):")
            if clearance_violations:
                print(f"  Clearance: {len(clearance_violations)}")
            if drill_violations:
                print(f"  Drill clearance: {len(drill_violations)}")
            if mask_violations:
                print(f"  Mask-to-copper: {len(mask_violations)}")
            if copper_violations:
                print(f"  Copper gap (same-net): {len(copper_violations)}")
            if redundant_violations:
                by_rule: dict[str, int] = {}
                for v in redundant_violations:
                    by_rule[v.type_str] = by_rule.get(v.type_str, 0) + 1
                print(
                    "  Redundant copper: "
                    + ", ".join(
                        f"{k.removeprefix('redundant_copper_')}={n}"
                        for k, n in sorted(by_rule.items())
                    )
                )
            if acute_violations:
                print(f"  Sharp trace corner (acute branch): {len(acute_violations)}")
            if non_targeted_count > 0:
                print(
                    f"Also found {non_targeted_count} non-repairable "
                    f"violation(s) (edge clearance, dimension, silkscreen, etc.)"
                )

        # Snapshot and baseline connectivity before the repair pass.
        # Issue #2851: we record the full ConnectivityResult (when
        # available) alongside the count so the post-pass rollback can
        # attribute regressions to specific nets and undo only the
        # offending subset of nudges.  The simple count is what the
        # rollback *decision* is based on (preserving the legacy
        # _count_connected_nets mock surface used by existing tests).
        snapshot: bytes | None = None
        baseline_conn: int | None = None
        baseline_report = None
        if do_connectivity_check:
            load_for_snapshot = output_path if pass_num > 1 else pcb_path
            if load_for_snapshot.exists():
                snapshot = load_for_snapshot.read_bytes()
                baseline_conn = _count_connected_nets(load_for_snapshot)
                baseline_report = _connectivity_report(load_for_snapshot)

        # Run single-pass repairs
        clearance_result, drill_result, copper_result = _run_single_pass(
            report=report,
            pcb_path=pcb_path,
            output_path=output_path,
            clearance_violations=clearance_violations,
            drill_violations=drill_violations,
            copper_violations=copper_violations,
            max_displacement=args.max_displacement,
            margin=args.margin,
            dry_run=args.dry_run,
            pass_number=pass_num,
            local_reroute=args.local_reroute,
            design_rules=drill_design_rules,
            manufacturer=args.mfr,
            layers=args.layers,
        )

        mask_result = MaskRepairResult()
        if mask_violations:
            mask_result = _run_mask_pass(
                report=report,
                args=args,
                pcb_path=pcb_path,
                output_path=output_path,
                mask_violations=mask_violations,
                pass_number=pass_num,
                earlier_saved=(
                    clearance_result.repaired + drill_result.repaired + copper_result.repaired > 0
                ),
                design_rules=drill_design_rules,
            )

        redundant_result = RedundantCopperResult()
        if redundant_violations:
            redundant_result = _run_redundant_copper_pass(
                report=report,
                args=args,
                pcb_path=pcb_path,
                output_path=output_path,
                violations=redundant_violations,
                pass_number=pass_num,
                earlier_saved=(
                    clearance_result.repaired
                    + drill_result.repaired
                    + copper_result.repaired
                    + mask_result.repaired
                    > 0
                ),
                design_rules=drill_design_rules,
            )

        acute_result = AcuteBranchResult()
        if acute_violations:
            acute_result = _run_acute_branch_pass(
                report=report,
                args=args,
                pcb_path=pcb_path,
                output_path=output_path,
                violations=acute_violations,
                pass_number=pass_num,
                earlier_saved=(
                    clearance_result.repaired
                    + drill_result.repaired
                    + copper_result.repaired
                    + mask_result.repaired
                    + redundant_result.repaired
                    > 0
                ),
                design_rules=drill_design_rules,
            )

        repaired_this_pass = (
            clearance_result.repaired
            + drill_result.repaired
            + mask_result.repaired
            + copper_result.repaired
            + redundant_result.repaired
            + acute_result.repaired
        )

        # Post-pass connectivity check and rollback
        after_conn: int | None = None
        rolled_back = False
        partial_rolled_back = False
        reverted_uuids: tuple[str, ...] = ()
        if (
            snapshot is not None
            and baseline_conn is not None
            and baseline_conn >= 0
            and not args.dry_run
            and repaired_this_pass > 0
            and output_path.exists()
        ):
            after_conn = _count_connected_nets(output_path)
            if after_conn >= 0 and after_conn < baseline_conn:
                # Connectivity decreased -- try granular rollback first.
                after_report = _connectivity_report(output_path)
                regressed = _regressed_nets(baseline_report, after_report)
                if mask_result.repaired:
                    from kicad_tools.schema.pcb import PCB

                    if _guard_mask(args) or any(
                        zone.keepout is None for zone in PCB.load(output_path).zones
                    ):
                        # Selective undo changes the geometry the guard verified.
                        # With pours it also invalidates the saved fills. Use the
                        # bulk rollback path to restore the complete pre-pass board.
                        regressed = set()
                if redundant_result.repaired or acute_result.repaired:
                    # Issues #10667 / #10732: the verified edits are re-checked
                    # as one saved board; restore the complete pre-pass board.
                    regressed = set()

                reverted_all, kept_count, reverted_uuid_list = _attempt_granular_rollback(
                    output_path=output_path,
                    clearance_result=clearance_result,
                    drill_result=drill_result,
                    mask_result=mask_result,
                    copper_result=copper_result,
                    redundant_result=redundant_result,
                    acute_result=acute_result,
                    regressed=regressed,
                    snapshot=snapshot,
                    pass_number=pass_num,
                )

                if reverted_all:
                    # Full bulk rollback (legacy behavior).  All applied
                    # nudges were thrown away.
                    rolled_back = True
                    connectivity_rollback_occurred = True
                    repaired_this_pass = 0
                    print(
                        f"Warning: pass {pass_num} decreased connectivity "
                        f"({baseline_conn} -> {after_conn} nets); rolled back.",
                        file=sys.stderr,
                    )
                else:
                    # Partial granular rollback: ``kept_count`` nudges
                    # survived, ``len(reverted_uuid_list)`` were reverted.
                    partial_rolled_back = True
                    reverted_uuids = tuple(reverted_uuid_list)
                    reverted_count = len(reverted_uuid_list)
                    repaired_this_pass = kept_count
                    pre_undo_after = after_conn
                    # Re-measure connectivity so the JSON/text output
                    # reports the post-undo state, not the (worse)
                    # pre-undo state.  This is one extra
                    # ConnectivityValidator call -- still O(1) in N.
                    new_after = _count_connected_nets(output_path)
                    if new_after >= 0:
                        after_conn = new_after
                    print(
                        f"Warning: pass {pass_num} initially decreased "
                        f"connectivity ({baseline_conn} -> {pre_undo_after} nets); "
                        f"reverted {reverted_count} of "
                        f"{reverted_count + kept_count} nudge(s) on regressed "
                        f"net(s) {sorted(regressed)!r}; "
                        f"now {after_conn} connected net(s).",
                        file=sys.stderr,
                    )

        pass_results.append(
            PassResult(
                pass_number=pass_num,
                violations_before=total_targeted,
                repaired=repaired_this_pass,
                clearance_result=clearance_result,
                drill_result=drill_result,
                non_targeted_count=non_targeted_count,
                mask_result=mask_result,
                copper_result=copper_result,
                redundant_result=redundant_result,
                acute_result=acute_result,
                connectivity_before=baseline_conn,
                connectivity_after=after_conn,
                connectivity_rolled_back=rolled_back,
                reverted_uuids=reverted_uuids,
                connectivity_partial_rollback=partial_rolled_back,
            )
        )

        # Stop if rolled back -- no point continuing
        if rolled_back:
            break

        # Stop if no progress
        if repaired_this_pass == 0:
            break

        # Re-run detection for next pass (unless this is the last allowed pass)
        # with the same engine and the input's project rules (Issue #6431).
        if pass_num < effective_max_passes:
            next_report = _detect(output_path, pcb_path, args)
            if _guard_mask(args) and _mask_assessment_missing(next_report):
                raise _MaskAssessmentFailed("could not complete mask detection for the next pass")
            if next_report is None:
                break
            report = next_report

    # Issue #6431: the authoritative re-check.  A dry run changes nothing, so
    # there is nothing to re-check; its counts are labelled as predictions.
    recheck: Recheck | None = None
    if not args.dry_run and pass_results:
        board_after = _run_result_board(pass_results, output_path, pcb_path)
        if audit:
            last_edit = next((p for p in reversed(pass_results) if p.repaired), None)
            if output_path.exists() and last_edit and not last_edit.mask_result.repaired:
                _refill_mixed_candidate(board_after, pcb_path)
            if audit.compare(original, board_after.read_text(), "final"):
                raise CreepageVerificationError("Final board worsens creepage")
        recheck = _final_recheck(board_after, pcb_path, args)

    # Output results
    if not args.quiet:
        _print_results(
            pass_results,
            args.format,
            preview,
            args.max_displacement,
            args.max_passes,
            recheck=recheck,
            creepage=audit,
        )

    # --verify: kct check's rule set on the (potentially modified) output and
    # a before/after delta.  Same rule set as the re-check above.
    if args.verify and not args.dry_run:
        verify_after = _run_python_drc(
            _run_result_board(pass_results, output_path, pcb_path),
            manufacturer=args.mfr,
            layers=args.layers,
            project_pcb_path=pcb_path,
            **_copper_gap_kwargs(args),
        )
        if verify_before is not None and verify_after is not None:
            before_count = len(verify_before.violations)
            after_count = len(verify_after.violations)
            delta = before_count - after_count
            if not args.quiet:
                print(f"\n{'=' * 60}", file=human_out)
                print("VERIFICATION (pure-Python DRC, kct check rule set)", file=human_out)
                print(f"{'=' * 60}", file=human_out)
                print(f"  Before repair: {before_count} violation(s)", file=human_out)
                print(f"  After repair:  {after_count} violation(s)", file=human_out)
                if delta > 0:
                    print(f"  Resolved:      {delta}", file=human_out)
                elif delta == 0:
                    print("  No change in violation count.", file=human_out)
                else:
                    print(f"  WARNING: {-delta} new violation(s) introduced!", file=human_out)
                print(
                    "\nThese counts use kct check's rule set (net-class map, project "
                    "netclasses, path-dependent rules) for consistent comparison.",
                    file=human_out,
                )

    # Issue #9331: a nudge moves copper that waiver keys embed, so entries
    # that waived a finding before the edit may match nothing now.
    # Report-only; it never changes the exit code or the repair output.
    if not args.quiet and pass_results:
        _print_waiver_invalidation_report(
            args,
            pcb_path,
            output_path,
            pass_results,
            initial_report,
            first_pass_targets,
            waiver_before_board,
            drill_design_rules,
            human_out,
        )

    # Exit code: 0 = all repaired (the re-check finds no targeted error and
    #                no non-repairable violation was detected),
    #            1 = no violations found/no progress,
    #            2 = violations remain (unrepaired, non-repairable, or the
    #                re-check could not run),
    #            3 = connectivity rollback (a failed guarded mask assessment is
    #                reported separately as exit 4 by the command entry point).
    if connectivity_rollback_occurred:
        return 3
    final_pass = pass_results[-1] if pass_results else None
    if final_pass is None:
        return 0
    non_targeted = final_pass.non_targeted_count
    total_repaired = sum(p.repaired for p in pass_results)
    if recheck is not None:
        if not recheck.ran:
            return 2
        if total_repaired == 0:
            # Nothing was repaired: never claim success, whatever the board
            # now measures (a clean re-check means the report was stale).
            if args.only in ("redundant-copper", "acute-branch") and recheck.remaining:
                # Issue #10667 / #10732: findings the transaction put back
                # "remain" (2); "no progress" (1) is for a run that found
                # nothing to do.
                return 2
            return 1 if non_targeted == 0 else 2
        remaining_targeted = recheck.remaining
        non_targeted = max(non_targeted, recheck.other_errors)
    else:
        # Dry run: a prediction from the repairer's own (re-measured) counts.
        remaining_targeted = final_pass.violations_before - final_pass.repaired
    remaining_total = remaining_targeted + non_targeted
    if remaining_total == 0:
        return 0
    if final_pass.repaired == 0 and non_targeted == 0:
        return 1
    return 2


def _print_waiver_invalidation_report(
    args: argparse.Namespace,
    pcb_path: Path,
    output_path: Path,
    pass_results: list[PassResult],
    initial_report: DRCReport,
    first_pass_targets: tuple[list, ...] | None,
    before_board,
    design_rules: DesignRules | None,
    human_out,
) -> None:
    """Report waiver sidecar keys this edit invalidated (Issue #9331).

    Silent when the edit changed no copper (nothing repaired, or every
    repair was rolled back) or when no waivers sidecar is discoverable for
    the input board.  Under ``--dry-run`` the predicted repairs are re-run
    on a throwaway copy of the board so the preview shows what the edit
    *would* orphan.  Goes to ``human_out`` (stderr under ``--format json``,
    so stdout stays a single JSON document); never changes the exit code.
    """
    if first_pass_targets is None or before_board is None:
        return
    applied = any(p.repaired > 0 and not p.connectivity_rolled_back for p in pass_results)
    if not applied:
        return
    try:
        from kicad_tools.cli.check_cmd import waiver_invalidation_report_lines
        from kicad_tools.schema.pcb import PCB

        if args.dry_run:
            # Re-run the predicted pass-1 repairs on a throwaway copy of the
            # board; the input's project rules ride along so the collateral
            # checks see the same clearances the real pass would.  The report
            # runs while the copy still exists: the findings pipeline re-opens
            # the board under ``PCB.path``.
            with tempfile.TemporaryDirectory(prefix="kct_fixdrc_waive_") as tmp:
                sim = Path(tmp) / "preview.kicad_pcb"
                shutil.copy2(pcb_path, sim)
                for suffix in (".kicad_pro", ".kicad_dru"):
                    sidecar = pcb_path.with_suffix(suffix)
                    if sidecar.exists():
                        shutil.copy2(sidecar, sim.with_suffix(suffix))
                _run_single_pass(
                    report=initial_report,
                    pcb_path=sim,
                    output_path=sim,
                    clearance_violations=first_pass_targets[0],
                    drill_violations=first_pass_targets[1],
                    copper_violations=first_pass_targets[2],
                    max_displacement=args.max_displacement,
                    margin=args.margin,
                    dry_run=False,
                    pass_number=1,
                    local_reroute=args.local_reroute,
                    design_rules=design_rules,
                )
                lines = waiver_invalidation_report_lines(pcb_path, before_board, PCB.load(sim))
        else:
            lines = waiver_invalidation_report_lines(pcb_path, before_board, PCB.load(output_path))
    except Exception as e:  # noqa: BLE001 - the report must never fail the command
        print(f"WARNING: waiver invalidation report skipped: {e}", file=human_out)
        return
    for line in lines:
        print(line, file=human_out)


def _waiver_report_before_board(pcb_path: Path):
    """Pre-edit geometry for the waiver-invalidation report, or ``None``.

    fix-drc overwrites its input when ``--output`` is not given, so the
    board must be captured before the first repair pass.  ``None`` (no
    sidecar next to the board) skips the report entirely -- and the extra
    load.
    """
    try:
        from kicad_tools.schema.pcb import PCB
        from kicad_tools.validate.rules.waivers import discover_waivers_sidecar

        if discover_waivers_sidecar(pcb_path) is None:
            return None
        return PCB.load(pcb_path)
    except Exception:  # noqa: BLE001 - the report must never fail the command
        return None


def _run_single_pass(
    *,
    report: DRCReport,
    pcb_path: Path,
    output_path: Path,
    clearance_violations: list,
    drill_violations: list,
    max_displacement: float,
    margin: float,
    dry_run: bool,
    pass_number: int = 1,
    local_reroute: bool = False,
    design_rules: DesignRules | None = None,
    manufacturer: str = "jlcpcb",
    layers: int | None = None,
    copper_violations: list | None = None,
) -> tuple[RepairResult, DrillRepairResult, CopperGapResult]:
    """Execute a single repair pass (clearance + drill + copper gap).

    When ``design_rules`` is provided it is forwarded to the drill-clearance
    and copper-gap repairers so every via slide/move is re-validated against
    the shared clearance engine before it is applied (issue #4408) -- a move
    that would introduce a new violation is declined rather than
    mis-placing the via.
    """
    clearance_result = RepairResult()
    drill_result = DrillRepairResult()
    copper_result = CopperGapResult()
    clearance_saved = False

    if clearance_violations:
        try:
            # For pass 2+, load from output_path (which has the previous pass's saved result).
            # On pass 1, output_path may equal pcb_path (no --output given), so this is safe.
            load_path = output_path if pass_number > 1 else pcb_path
            # The input board's project carries the netclass clearances the
            # repairer's collateral check needs (Issue #6431).
            repairer = ClearanceRepairer(load_path, project_pcb_path=pcb_path)
            clearance_result = repairer.repair_from_report(
                report,
                max_displacement=max_displacement,
                margin=margin,
                dry_run=dry_run,
                local_reroute=local_reroute,
            )
            if repairer.modified and not dry_run:
                repairer.save(output_path)
                clearance_saved = True
        except Exception as e:
            print(f"Error during clearance repair: {e}", file=sys.stderr)

    if drill_violations:
        try:
            # If clearance repair already wrote to output, load from there
            load_path = pcb_path
            if clearance_saved or (pass_number > 1 and output_path.exists()):
                load_path = output_path

            drill_repairer = DrillClearanceRepairer(load_path)
            drill_result = drill_repairer.repair(
                drill_violations,
                max_displacement=max_displacement,
                margin=margin,
                dry_run=dry_run,
                design_rules=design_rules,
            )
            if drill_result.repaired > 0 and not dry_run:
                drill_repairer.save(output_path)
        except Exception as e:
            print(f"Error during drill clearance repair: {e}", file=sys.stderr)

    if copper_violations:
        try:
            # Same chaining: load whatever the earlier repairers saved.
            load_path = pcb_path
            if (
                clearance_saved
                or (getattr(drill_result, "repaired", 0) > 0 and not dry_run)
                or (pass_number > 1 and output_path.exists())
            ):
                load_path = output_path

            from kicad_tools.schema.pcb import PCB

            _, policy = _board_gap_policy(PCB.load(load_path), manufacturer, layers)
            copper_repairer = CopperGapRepairer(
                load_path, project_pcb_path=pcb_path, fab_gap_policy=policy
            )
            copper_result = copper_repairer.repair_gaps(
                copper_violations,
                max_displacement=max_displacement,
                margin=margin,
                dry_run=dry_run,
                design_rules=design_rules,
            )
            if copper_result.repaired > 0 and not dry_run:
                copper_repairer.save(output_path)
        except Exception as e:
            print(f"Error during copper gap repair: {e}", file=sys.stderr)

    return clearance_result, drill_result, copper_result


_MASK_RULE_TYPES = (ViolationType.MASK_TO_COPPER, ViolationType.MASK_TO_COPPER_INCOMPLETE)


def _error_class(v: DRCViolation, split_parents: dict[str, str]) -> tuple:
    """Group topology findings by witness and clearance findings by net pair."""
    key = (v.type_str, tuple(sorted(v.nets)))
    if v.type_str == "sharp_trace_corner":
        # Match sharp corners by net, layer, and board coordinate (same 0.01 mm
        # precision as SharpTraceCornerRule's vertex identity) so a corner that
        # moves or replaces an old one never hides inside a proximity radius.
        return (
            *key,
            tuple(
                sorted((loc.layer, round(loc.x_mm, 2), round(loc.y_mm, 2)) for loc in v.locations)
            ),
        )
    if v.type_str.startswith("redundant_copper_") or v.type_str in {
        "pour_slot",
        "physical_copper_gap",
        "track_dangling",
        "via_dangling",
        "isolated_copper",
    }:
        # Distinguish nearby traces even when both fit inside the move tolerance.
        # Older and net-only reports have only the location to identify the witness.
        witness = v.witnesses or [item for item in v.items if not item.startswith("net:")]
        if witness:
            # A leg split off by a repair has a new uuid but is the same copper.
            witness = [split_parents.get(item, item) for item in witness]
            return (*key, tuple(sorted(witness)), tuple(loc.layer for loc in v.locations))
        return (*key, tuple((loc.layer, loc.x_mm, loc.y_mm) for loc in v.locations))
    # Clearance reports name tracks by geometry, which changes with the move.
    return key


def _split_parent_map(actions: list) -> dict[str, str]:
    """Map each uuid a repair split off to the original conductor's uuid."""
    parents: dict[str, str] = {}
    for action in actions:
        for bend in getattr(action, "bends", ()):
            parents[bend.added_uuid] = parents.get(bend.uuid, bend.uuid)
    return parents


def _new_errors(
    after: list[DRCViolation],
    baseline: list[DRCViolation],
    tolerance_mm: float,
    split_parents: dict[str, str],
) -> list[DRCViolation]:
    """After-run errors with no baseline counterpart of the same class nearby.

    An after error matches a baseline error when they share a class and one
    of the after error's reported points lies within ``tolerance_mm`` of one
    of the baseline error's -- close enough that the mask moves' displacement
    can account for the shift.  Each baseline error matches at most one after
    error, so a class whose count grew always leaves its surplus flagged.
    """
    remaining: dict[tuple, list[DRCViolation]] = {}
    for v in baseline:
        remaining.setdefault(_error_class(v, {}), []).append(v)
    new: list[DRCViolation] = []
    # Match errors first so a warning cannot consume the only baseline error.
    for v in sorted(after, key=lambda finding: not finding.is_error):
        bucket = remaining.get(_error_class(v, split_parents), [])
        eligible = ((i, b) for i, b in enumerate(bucket) if not v.is_error or b.is_error)
        if not v.locations:
            # Unlocatable: only an equally unlocatable baseline error of the
            # same class can be it.
            index = next((i for i, b in eligible if not b.locations), None)
        else:
            index = next(
                (
                    i
                    for i, b in eligible
                    if b.locations
                    and any(
                        a.layer == c.layer
                        and math.hypot(a.x_mm - c.x_mm, a.y_mm - c.y_mm) <= tolerance_mm
                        for a in v.locations
                        for c in b.locations
                    )
                ),
                None,
            )
        if index is None:
            new.append(v)
        else:
            del bucket[index]
    return new


def _blocks_repair(v: DRCViolation, args: argparse.Namespace) -> bool:
    """Whether a non-mask finding may veto a mask move: an error, or a warning
    under ``--no-new-warnings`` (issue #9424)."""
    if v.type in _MASK_RULE_TYPES:
        return False
    if v.is_error:
        return True
    return (
        bool(getattr(args, "no_new_warnings", False))
        and v.severity == Severity.WARNING
        and not v.waived
    )


def _moves_with_new_errors(
    *,
    after: DRCReport,
    actions: list,
    output_path: Path,
    pcb_path: Path,
    args: argparse.Namespace,
    baseline: DRCReport | None = None,
) -> set[str]:
    """Segment uuids of mask moves that a new non-mask error sits next to.

    The mask repairer gates a move on the manufacturer's clearance floor, which
    is below a net class's clearance, so a move can land between the two and
    only ``kct check`` sees it (Issue #9365). The guarded run supplies its
    pre-edit report. Other runs recheck a copy with this pass's moves undone.
    A pre-existing error is recognised by class (rule + net pair) and
    a location within the moves' displacement of its baseline counterpart; an
    error without such a counterpart is attributed to the moves whose copper
    is within reach of its location, or to every move when it has no location.

    With ``--no-new-warnings`` the same comparison also covers non-mask
    warnings (``pour_slot``, ``redundant_copper_*``), so a move that trades a
    mask error for a new warning is reverted (issue #9424).

    Cost: one extra pure-Python rule-set run per mask pass whose re-check
    reports any non-mask error (the common case on a board being repaired);
    cheaper than the re-check, which also runs kicad-cli twice for the mask
    assessment.
    """
    candidates = [v for v in after.violations if _blocks_repair(v, args)]
    if not candidates or not actions:
        return set()

    if baseline is None:
        with tempfile.TemporaryDirectory() as tmp:
            undo = MaskCopperRepairer(output_path)
            # Reverse application order: a grouped edit that dragged a shared
            # endpoint after an earlier action only rolls back last-applied-first
            # (issue #9958).
            if all(undo.undo_action(act) for act in reversed(actions)):
                base_path = Path(tmp) / output_path.name
                undo.save(base_path)
                baseline = _run_python_drc(
                    base_path,
                    manufacturer=args.mfr,
                    layers=args.layers,
                    project_pcb_path=pcb_path,
                )
    baseline_errors = (
        [v for v in baseline.violations if _blocks_repair(v, args)] if baseline is not None else []
    )
    # A pre-existing error's closest-approach point shifts by at most the
    # copper's own displacement (plus the engine's rounding); anything farther
    # from every baseline counterpart of its class is new.  A failed baseline
    # run or undo leaves ``baseline_errors`` empty, so every candidate reads
    # as new and the moves revert: fail closed.
    tolerance_mm = max(a.displacement_mm for a in actions) + 0.1
    split_parents = _split_parent_map(actions)
    new_errors = _new_errors(candidates, baseline_errors, tolerance_mm, split_parents)
    if not new_errors:
        return set()

    from shapely.geometry import Point  # type: ignore[import-untyped]

    moved = MaskCopperRepairer(output_path)
    geometry = {act.uuid: moved.moved_geometry(act) for act in actions}
    flagged: set[str] = set()
    for v in new_errors:
        if not v.locations:
            return set(geometry)  # cannot attribute it, so keep none of the moves
        # Attribution radius: the error's own requirement when the rule states
        # one (copper can miss it by that much from the moved edge), floored
        # at 0.25 mm (a rule without a requirement still sits within about a
        # trace width of the copper that caused it) plus 0.1 mm because the
        # reported point lies between the two copper edges, not on either.
        # The measured gap is added too: a finding between a moved conductor
        # and a via or hole reports at that item's centre/edge, one whole
        # gap inside its own copper from the moved edge (issue #9896: dragged
        # tracks' segment-to-via errors report at the via centre, ~0.3 mm
        # inside its annulus).
        reach = max(v.required_value_mm or 0.0, 0.25) + 0.1 + max(v.actual_value_mm or 0.0, 0.0)
        nearby = {
            uuid
            for uuid, geom in geometry.items()
            if geom is None
            or any(geom.distance(Point(loc.x_mm, loc.y_mm)) <= reach for loc in v.locations)
        }
        if not nearby and getattr(args, "no_new_warnings", False):
            return set(geometry)
        flagged.update(nearby)
    return flagged


def _new_mask_keys(
    before: DRCReport,
    after: DRCReport,
    *,
    guard_warnings: bool,
    split_parents: dict[str, str] | None = None,
) -> set[tuple[str, ...]]:
    """Compare unwaived findings by copper identity, severity and multiplicity.

    A leg split off an original conductor by a repair carries a new uuid, so
    ``split_parents`` maps it back before comparing: an unchanged warning on a
    retained leg is not new. The returned keys are the after board's own.
    """
    parents = split_parents or {}

    def identity(v: DRCViolation, mapped: bool) -> tuple:
        key = finding_key(v)
        if mapped and key:
            key = (*key[:-1], parents.get(key[-1], key[-1]))
        return key, tuple(loc.layer for loc in v.locations)

    def counts(report: DRCReport, include_warnings: bool, *, mapped: bool) -> Counter:
        return Counter(
            identity(v, mapped)
            for v in report.violations
            if v.type == ViolationType.MASK_TO_COPPER
            and not v.waived
            and (v.is_error or (include_warnings and v.severity == Severity.WARNING))
        )

    after_errors = counts(after, False, mapped=True)
    before_errors = counts(before, False, mapped=False)
    if not guard_warnings:
        excess = set(after_errors) - set(before_errors)
    else:
        excess = set(after_errors - before_errors)
        # The combined count admits an error-to-warning downgrade. Checking
        # errors separately prevents an earlier warning from covering an error.
        excess |= set(counts(after, True, mapped=True) - counts(before, True, mapped=False))
    return {
        finding_key(v)
        for v in after.violations
        if v.type == ViolationType.MASK_TO_COPPER and identity(v, mapped=True) in excess
    }


def _persisting_mask_conductors(
    violations: list[DRCViolation], parents: dict[str, str]
) -> set[str]:
    """Identify original conductors still carrying mask errors after a repair."""
    return {
        parents.get(key[-1], key[-1])
        for v in mask_copper_violations(violations)
        if (key := finding_key(v))
    }


def _persisting_mask_openings(violations: list[DRCViolation], conductor: str) -> set[str]:
    """Opening uuids on which ``conductor`` still carries a mask error.

    A pour relief edits one pad of a zone that may carry findings on other
    pads (issue #10664); only the pad it edited decides whether it cleared.
    """
    return {
        opening
        for v in mask_copper_violations(violations)
        if (key := finding_key(v)) and key[-1] == conductor
        for opening in key[:-1]
    }


def _mask_action_nets(action: MaskRepairAction | MaskNudgeAction) -> set[str]:
    """Every named net whose copper an action moves (primary plus any slid foreign net)."""
    return {action.net_name, *getattr(action, "extra_nets", ())} - {""}


def _mask_action_touches(action: MaskRepairAction | MaskNudgeAction, touched: set[str]) -> bool:
    """Whether a new mask finding names anything a move owns.

    A recentre owns its conductor and pad; a grouped nudge (issue #9896)
    additionally owns every opening it was computed to clear and every
    same-net end it dragged, so a new finding on a dragged track or against
    a second opening reverts the whole grouped edit.
    """
    if (
        action.uuid in touched
        or action.pad_uuid in touched
        or any(bend.added_uuid in touched for bend in action.bends)
    ):
        return True
    for opening in getattr(action, "openings", ()):
        if opening in touched:
            return True
    for joined in getattr(action, "joined", ()):
        if joined and joined[0] in touched:
            return True
    return any(len(point) >= 2 and point[1] in touched for point in getattr(action, "points", ()))


def _mask_pad_islands(board: Path, nets: set[str] | None) -> dict[str, list[frozenset]]:
    """Physical pad groups on the edited nets, including partially routed nets."""
    from kicad_tools.analysis.net_status import NetStatusAnalyzer

    analyzer = NetStatusAnalyzer(board, strict=True)
    statuses = analyzer.analyze() if nets is None else analyzer.analyze_nets(nets)
    # Native refill may reorder footprints. A pad's place, layer and pin
    # identify its physical land even when two footprints share a display ref.
    return {
        net.net_name: [
            frozenset(
                (pad.full_name, tuple(round(c, 6) for c in pad.position), tuple(sorted(pad.layers)))
                for pad in island
            )
            for island in net.islands
        ]
        for net in statuses.nets
    }


def _split_mask_nets(before: dict[str, list[frozenset]], board: Path) -> set[str]:
    after = _mask_pad_islands(board, set(before))
    return {
        name
        for name, groups in before.items()
        if any(not any(group <= intact for intact in after.get(name, [])) for group in groups)
    }


class _MaskPadConnectionLost(RuntimeError):
    """A saved repair split a previously connected group of pads."""


def _mask_native_pad_groups(board: Path) -> list[frozenset[str]]:
    """Read KiCad's physical pad groups on the private, project-staged board."""
    from kicad_tools.drc import _native_pad_groups
    from kicad_tools.validate.mask_copper_geometry import _resolve_native_python_command

    stage = board.parent.resolve()
    command, reason = _resolve_native_python_command(None, stage)
    if command is None:
        raise RuntimeError(reason)
    worker = stage / "_native_pad_groups.py"
    shutil.copyfile(_native_pad_groups.__file__, worker)
    result = subprocess.run(
        [*command, str(worker), str(board.resolve())],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"KiCad could not read saved pad connectivity: {result.stderr.strip()}")
    return [frozenset(group) for group in json.loads(result.stdout)]


@dataclass
class _MaskNativeState:
    errors: Counter = field(default_factory=Counter)
    opens: int = 0
    clearance_gaps: dict[tuple, list[float]] = field(default_factory=dict)

    def worsened_clearance(self, before: _MaskNativeState) -> tuple[float, float] | None:
        for key, gaps in self.clearance_gaps.items():
            previous = before.clearance_gaps.get(key, [])
            # A pair can have several witnesses. Compare the worst remaining
            # gaps in order, allowing a repair to remove or improve a witness.
            for old, new in zip(sorted(previous), sorted(gaps), strict=False):
                if new < old - 1e-6:
                    return old, new
        return None


def _mask_native_state(board: Path) -> _MaskNativeState:
    """Read the native errors and opens on the copper actually stored on disk."""
    from kicad_tools.drc.geometric import run_geometric_drc

    report = run_geometric_drc(board, refill_zones=False, all_track_errors=True)
    if not report.ran:
        raise RuntimeError(f"could not check saved copper: {report.note}")
    state = _MaskNativeState(opens=report.unconnected_count)
    for v in report.error_violations:
        items: tuple[str, ...] | tuple[tuple[float, float, str], ...]
        if v.type_str == "invalid_outline" and v.items == ["PCB"]:
            # KiCad assigns the whole-board marker a fresh UUID on each read.
            # Compare the reported outline location across the two DRC runs.
            items = tuple((loc.x_mm, loc.y_mm, loc.layer) for loc in v.locations)
        else:
            items = tuple(sorted(v.item_uuids if any(v.item_uuids) else v.items))
        key = (v.type_str, v.rule, items)
        state.errors[key] += 1
        if (
            v.type_str in {"clearance", "hole_clearance", "copper_edge_clearance"}
            and v.actual_value_mm is not None
        ):
            state.clearance_gaps.setdefault((*key, v.required_value_mm), []).append(
                v.actual_value_mm
            )
    return state


def _run_mask_pass(
    *,
    report: DRCReport,
    args: argparse.Namespace,
    pcb_path: Path,
    output_path: Path,
    mask_violations: list,
    pass_number: int,
    earlier_saved: bool,
    design_rules: DesignRules | None,
) -> MaskRepairResult:
    """Re-centre own-pad track entries, then keep only moves the re-check confirms.

    The repairer cannot run the native mask assessment, so after saving, the
    board is re-checked with ``kct check``'s rules (Issue #9334).  A move is
    reverted when the segment still carries a ``mask_to_copper`` error, or when
    a finding appears that was not in ``report`` and names the moved segment or
    its pad.  It is also reverted when a non-mask error appears that the
    pre-move board did not have and sits next to the moved copper: the
    repairer's own gate uses the manufacturer floor, which is below a net
    class's clearance (Issue #9365).  If the re-check cannot run, every move of
    this pass is reverted: an unverified move is never kept.
    """
    result = MaskRepairResult()
    load_path = pcb_path
    if not args.dry_run and output_path.exists() and (pass_number > 1 or earlier_saved):
        load_path = output_path
    try:
        repairer = MaskCopperRepairer(load_path, project_pcb_path=pcb_path, will_refill=True)
        request = default_request_for_manufacturer(args.mfr)
        result = repairer.repair(
            mask_violations,
            max_displacement=args.max_displacement,
            dry_run=args.dry_run,
            margin_mm=args.mask_margin,
            clearance_mm=design_rules.min_clearance_mm if design_rules is not None else None,
            design_rules=design_rules,
            warning_clearance_mm=(
                request.policy.warning_clearance_mm if request and request.policy else None
            ),
        )
        if args.dry_run or not result.actions:
            return result
        with _with_project_rules(
            load_path,
            pcb_path,
            private=True,
            reinforcement_board=output_path if _guard_mask(args) else None,
        ) as candidate:
            before = MaskCopperRepairer(candidate)
            repairer.align_moved_tracks(
                before, result, design_rules.min_clearance_mm if design_rules is not None else None
            )
            if not result.actions:
                return result
            has_zones = any(zone.find("keepout") is None for zone in repairer.doc.find_all("zone"))
            edited_nets = {net for act in result.actions for net in _mask_action_nets(act)}
            pad_islands = (
                _mask_pad_islands(candidate, None if has_zones else edited_nets)
                if not args.no_connectivity_check
                else {}
            )
            # Nudges, pull-ins and entry extensions can cross project clearance
            # or keepout boundaries even when pad connectivity is skipped.
            check_copper = any(
                isinstance(action, MaskNudgeAction) or action.action in {"pull_in", "extend_entry"}
                for action in result.actions
            )
            bend_nets = {action.net_name for action in result.actions if action.bends}
            extra_contact_nets = {
                net for action in result.actions for net in getattr(action, "extra_nets", ())
            }
            # Refill can split existing copper even when a move added no segment.
            contact_nets = (
                (edited_nets | before.pour_nets())
                if has_zones
                else (bend_nets | extra_contact_nets)
            )
            before_native = (
                _mask_native_state(candidate) if has_zones or check_copper or bend_nets else None
            )
            # On a partially connected board one new contact can hide a split,
            # even on the same net. Keep KiCad's actual pad groups for that case.
            native_groups = (
                _mask_native_pad_groups(candidate)
                if before_native is not None and not args.no_connectivity_check
                else []
            )
            # For a targeted live run, detection already checked this pass's
            # unedited board with the same project rules. A supplied report, or
            # copper saved by another repair earlier in this pass, cannot stand
            # in for that comparison.
            guard_baseline = None
            if getattr(args, "no_new_warnings", False):
                guard_baseline = report
                if args.only != "mask-copper" or args.drc_report or earlier_saved:
                    guard_baseline = _run_python_drc(
                        load_path,
                        manufacturer=args.mfr,
                        layers=args.layers,
                        project_pcb_path=pcb_path,
                        mask_copper=True,
                        guard_warnings=True,
                    )
                if _mask_assessment_missing(guard_baseline):
                    raise _MaskAssessmentFailed("could not complete the pre-edit mask assessment")
            proposed = len(result.actions)
            repairer.save(candidate)
            from kicad_tools.cli.runner import run_refill_zones

            audit = getattr(args, "creepage", None)

            def refill_candidate() -> None:
                refill = run_refill_zones(candidate, require_save=True)
                if not refill.success:
                    message = f"could not persist repaired zone fills: {refill.stderr}"
                    if _guard_mask(args):
                        raise _MaskAssessmentFailed(message)
                    if audit:
                        raise CreepageVerificationError(message)
                    raise RuntimeError(message)

            def lost_planes(checker: MaskCopperRepairer) -> set[str]:
                """Escape actions whose via no longer touches the plane it left.

                The refill is what rejoins a relocated plane via to its zone
                (issue #10822), so the contact the repair verified before the
                move is read again from the saved fills here.
                """
                return {
                    act.uuid
                    for act in result.actions
                    if isinstance(act, MaskEscapeAction)
                    and not set(act.plane_zones) <= checker.plane_contact_zones(act.uuid)
                }

            def lost_contacts(checker: MaskCopperRepairer, *, planes: bool = False) -> set[str]:
                if not contact_nets:
                    return set()
                removed = {
                    act.uuid for act in result.actions if isinstance(act, MaskFragmentAction)
                }
                # A straightened escape folds one leg into the other on
                # purpose (issue #10822); that leg has no successor to compare.
                removed |= {
                    uid for act in result.actions for uid in getattr(act, "removed_uuids", ())
                }
                if removed:
                    lost = checker.disconnected_copper_nets(before, contact_nets, removed=removed)
                else:
                    lost = checker.disconnected_copper_nets(before, contact_nets)
                if planes:
                    # Only the fail-closed check after the final refill treats a
                    # lost plane as the net's lost contact; the per-action
                    # grading reverts the escape alone, under its own reason.
                    lost |= {
                        net
                        for act in result.actions
                        if isinstance(act, MaskEscapeAction) and act.uuid in lost_planes(checker)
                        for net in _mask_action_nets(act)
                    }
                return lost

            # Refill zone pours before grading so moved tracks and via antipads
            # are checked against the copper that will actually be published (#9939).
            if has_zones:
                refill_candidate()
            checker = MaskCopperRepairer(candidate) if result.actions else None
            _verify_mask_actions(
                result,
                report,
                args,
                pcb_path,
                candidate,
                pad_islands,
                creepage_before=load_path if audit else None,
                pass_number=pass_number,
                lost_contacts=lost_contacts(checker) if checker is not None else set(),
                lost_planes=lost_planes(checker) if checker is not None else set(),
                guard_baseline=guard_baseline,
            )
            if result.actions and result.repaired < proposed:
                if has_zones:
                    refill_candidate()
                lost = lost_contacts(MaskCopperRepairer(candidate), planes=True)
                if lost:
                    raise _MaskPadConnectionLost(
                        f"saved repair disconnected copper on {', '.join(sorted(lost))}"
                    )
            if result.actions and before_native is not None:
                saved_native = _mask_native_state(candidate)
                new_errors = (saved_native.errors - before_native.errors).total()
                check_opens = has_zones or not args.no_connectivity_check
                if new_errors or (check_opens and saved_native.opens > before_native.opens):
                    raise _MaskBatchRejected(
                        "new_drc_error",
                        "saved mask repair introduced native errors or opens "
                        f"({new_errors} new errors, native opens {before_native.opens} to {saved_native.opens})",
                    )
                worsened = saved_native.worsened_clearance(before_native)
                if worsened is not None:
                    old_gap, new_gap = worsened
                    raise _MaskBatchRejected(
                        "would_violate_clearance",
                        f"saved mask repair reduced native clearance from {old_gap:.4f} "
                        f"to {new_gap:.4f} mm under the same rule",
                    )
                if native_groups:
                    membership = {
                        pad: group for group in _mask_native_pad_groups(candidate) for pad in group
                    }
                    if any(
                        not group <= membership.get(next(iter(group)), frozenset())
                        for group in native_groups
                    ):
                        raise _MaskPadConnectionLost(
                            "saved mask repair disconnected previously connected native pads"
                        )
            if result.actions and (has_zones or result.repaired < proposed):
                # Undoing one proposal or refilling a pour changes the actual
                # final copper after the first per-action check.
                if pad_islands and _split_mask_nets(pad_islands, candidate):
                    raise _MaskPadConnectionLost(
                        "final saved board disconnected previously connected pads"
                    )
                final_gaps = _ElbowGapCheck(result)
                final = _run_python_drc(
                    candidate,
                    manufacturer=args.mfr,
                    layers=args.layers,
                    project_pcb_path=pcb_path,
                    mask_copper=True,
                    guard_warnings=guard_baseline is not None,
                    elbow_gaps=final_gaps,
                )
                if final is None or _mask_assessment_missing(
                    final, require_coverage=guard_baseline is not None
                ):
                    raise RuntimeError("could not verify mask openings on the final saved board")
                parents = _split_parent_map(result.actions)
                new_keys = _new_mask_keys(
                    guard_baseline or report,
                    final,
                    guard_warnings=guard_baseline is not None,
                    split_parents=parents,
                )
                touched = {uid for key in new_keys for uid in key}
                if new_keys and (
                    guard_baseline is not None
                    or any(_mask_action_touches(a, touched) for a in result.actions)
                ):
                    raise _MaskBatchRejected(
                        "new_mask_finding", "final saved mask repair introduced new mask findings"
                    )
                if (
                    any(
                        _action_finding_persists(a, final.violations, parents)
                        for a in result.actions
                    )
                    or final_gaps.missed
                ):
                    raise _MaskBatchRejected(
                        "finding_not_cleared",
                        "mask openings failed verification on the final saved board",
                    )
                if _moves_with_new_errors(
                    after=final,
                    actions=result.actions,
                    output_path=candidate,
                    pcb_path=pcb_path,
                    args=args,
                    baseline=guard_baseline,
                ):
                    raise _MaskBatchRejected(
                        "new_drc_error", "final saved mask repair introduced new DRC findings"
                    )
            if result.actions:
                skewed = (
                    MaskCopperRepairer(candidate).off_angle_tracks() - before.off_angle_tracks()
                )
                if skewed:
                    raise MaskTraceAngleError(
                        f"saved repair introduced off-angle tracks {', '.join(sorted(skewed))}"
                    )
                atomic_write_text(output_path, candidate.read_text())
            elif (
                not audit
                and not _guard_mask(args)
                and output_path != load_path
                and not output_path.exists()
            ):
                atomic_write_text(output_path, load_path.read_text())
    except (_MaskAssessmentFailed, CreepageVerificationError):
        raise
    except Exception as e:
        print(f"Error during mask-to-copper repair: {e}", file=sys.stderr)
        reason = "recheck_unavailable"
        if isinstance(e, _MaskPadConnectionLost):
            reason = "pad_connection_lost"
        elif isinstance(e, MaskTraceAngleError):
            reason = "would_bend_trace"
        elif isinstance(e, _MaskBatchRejected):
            if getattr(args, "no_new_warnings", False):
                reason = e.reason
        elif _guard_mask(args):
            raise _MaskAssessmentFailed(f"could not verify mask repair: {e}") from e
        # Actions the selective rollback already disposed of keep their
        # specific reason; the fallback must not report an action under a
        # second reason (issue #9958).
        disposed = {u.uuid for u in result.unrepaired if u.reason in _VERIFY_DISPOSITIONS}
        for act in result.actions:
            if act.uuid not in disposed:
                result.unrepaired.append(
                    MaskUnrepaired(reason=reason, uuid=act.uuid, detail=str(e))
                )
        result.actions = []
        result.repaired = 0
    return result


#: Reasons the selective rollback (``_verify_mask_actions``) reports per
#: action; the fail-closed fallback re-reports only actions without one of
#: these, so each action appears under exactly one reason (issue #9958).
_VERIFY_DISPOSITIONS = frozenset(
    {
        "recheck_unavailable",
        "pad_connection_lost",
        "finding_not_cleared",
        "new_mask_finding",
        "mask_margin_not_met",
        "creepage_worse",
        "new_drc_error",
        "would_bend_trace",
        "plane_contact_lost",
    }
)


def _redundant_offenders(
    new: list[DRCViolation],
    repairer: RedundantCopperRepairer,
    board: Path,
) -> list[tuple[Any, str, list[str]]]:
    """``(edit, reason, dangling uuids)`` per edit a new finding sits next to.

    A finding is brought to the edits whose copper (taken off, trimmed or put
    on) lies within reach of its reported points on its layer, and whose net
    it names when it names any.  A dangling track names its own uuid: an
    added leg points at its edit, a board track at the edit that removed the
    copper its free end landed on -- and that uuid travels with the verdict,
    so a covered edit can widen to take the stub off.  A finding that matches
    no edit is charged to every edit on its nets, or to all of them when it
    names none or cannot be located: a new finding nobody owns still reverts
    the run, never passes it.
    """
    from shapely.geometry import Point

    from kicad_tools.schema.pcb import PCB

    ox, oy = PCB.load(board)._board_origin
    edits = list(repairer.edits)
    geometry = {id(edit): repairer.touched_geometry(edit) for edit in edits}
    by_added = {s.uuid: edit for edit in edits for s in edit.added}
    offenders: list[tuple[Any, str, list[str]]] = []
    for v in new:
        reason = v.type_str if v.is_error else f"new_{v.type_str}"
        points = [(loc.x_mm - ox, loc.y_mm - oy, loc.layer or "") for loc in v.locations]
        nets = set(v.nets)
        added_hits = [by_added[u] for u in v.witnesses if u in by_added]
        if added_hits:
            offenders.extend((edit, reason, []) for edit in added_hits)
            continue
        matched: list[Any] = []
        for edit in edits:
            geom = geometry[id(edit)]
            if nets and edit.net_name not in nets:
                continue
            if not points or any(
                geom.distance(Point(x, y)) <= _REDUNDANT_REACH_MM for x, y, _layer in points
            ):
                matched.append(edit)
        if not matched:
            matched = [e for e in edits if not nets or e.net_name in nets]
        if not matched:
            matched = list(edits)
        dangling = list(v.witnesses) if v.type_str == "track_dangling" else []
        offenders.extend((edit, reason, dangling) for edit in matched)
    return offenders


#: How far (mm) a new finding's reported point may lie from the copper an edit
#: touched and still be the edit's: a leg is at most a trace width from its
#: own centreline, and the rules report at the offending vertex or edge.
_REDUNDANT_REACH_MM = 0.75
#: Verified rounds per pass.  Each round either keeps every edit or puts at
#: least one back and plans its finding's next legal path; a chain has at
#: most a handful of paths, and a round that plans nothing new ends it.
_REDUNDANT_TXN_ROUNDS = 8


def _run_redundant_copper_pass(
    *,
    report: DRCReport,
    args: argparse.Namespace,
    pcb_path: Path,
    output_path: Path,
    violations: list,
    pass_number: int,
    earlier_saved: bool,
    design_rules: DesignRules | None,
) -> RedundantCopperResult:
    """Remove hidden tracks and rewrite staircases / detours, keeping only the
    edits the saved board confirms (Issue #10667).

    The repairer gates every edit with the rule's own shortcut gates before
    it is applied; the saved-board half of the verification is
    :func:`_run_copper_edit_pass`.  A covered edit whose removal left a stub
    dangling widens to remove the stub when the stub's copper lies inside
    same-net copper that stays.
    """

    def make(load_path: Path) -> RedundantCopperRepairer:
        from kicad_tools.cli.check_cmd import build_check_rule_set
        from kicad_tools.schema.pcb import PCB

        load = PCB.load(load_path)
        rule_set = build_check_rule_set(
            load_path, manufacturer=args.mfr, layers=args.layers, pcb=load
        )
        checker = rule_set.checker
        checker.fab_view = rule_set.manufacturer == "jlcpcb"
        outer, policy = _board_gap_policy(load, rule_set.manufacturer, args.layers)
        checker.fab_view_copper_oz = outer
        checker.fab_view_gap_policy = policy
        checker.mask_copper_request = default_request_for_manufacturer(rule_set.manufacturer)
        return RedundantCopperRepairer(
            load_path,
            rule=checker.redundant_copper_rule(),
            design_rules=design_rules,
            allow_junction_paths=True,
        )

    return _run_copper_edit_pass(
        make_repairer=make,
        empty_result=RedundantCopperResult,
        blocks_edit=lambda v: _blocks_redundant_edit(v, args),
        report=report,
        args=args,
        pcb_path=pcb_path,
        output_path=output_path,
        violations=violations,
        pass_number=pass_number,
        earlier_saved=earlier_saved,
        label="redundant-copper",
    )


def _run_acute_branch_pass(
    *,
    report: DRCReport,
    args: argparse.Namespace,
    pcb_path: Path,
    output_path: Path,
    violations: list,
    pass_number: int,
    earlier_saved: bool,
    design_rules: DesignRules | None,
) -> AcuteBranchResult:
    """Re-route the acute taps, keeping only the edits the saved board confirms
    (Issue #10732).

    The repairer gates every candidate with the ``redundant_copper`` rule's
    clearance, mask and slit gates and ``sharp_trace_corner``'s own test before
    it is applied; the saved-board half of the verification is
    :func:`_run_copper_edit_pass`.  A new ``redundant_copper`` warning vetoes
    an edit here as well: the strict factory check counts it next.
    """

    def make(load_path: Path) -> AcuteBranchRepairer:
        from kicad_tools.cli.check_cmd import build_check_rule_set
        from kicad_tools.schema.pcb import PCB

        load = PCB.load(load_path)
        rule_set = build_check_rule_set(
            load_path, manufacturer=args.mfr, layers=args.layers, pcb=load
        )
        checker = rule_set.checker
        checker.fab_view = rule_set.manufacturer == "jlcpcb"
        outer, policy = _board_gap_policy(load, rule_set.manufacturer, args.layers)
        checker.fab_view_copper_oz = outer
        checker.fab_view_gap_policy = policy
        checker.mask_copper_request = default_request_for_manufacturer(rule_set.manufacturer)
        return AcuteBranchRepairer(
            load_path, rule=checker.redundant_copper_rule(), design_rules=design_rules
        )

    return _run_copper_edit_pass(
        make_repairer=make,
        empty_result=AcuteBranchResult,
        blocks_edit=lambda v: _blocks_acute_edit(v, args),
        report=report,
        args=args,
        pcb_path=pcb_path,
        output_path=output_path,
        violations=violations,
        pass_number=pass_number,
        earlier_saved=earlier_saved,
        label="acute-branch",
    )


_EditResultT = TypeVar("_EditResultT", bound=RedundantCopperResult)


def _run_copper_edit_pass(
    *,
    make_repairer: Callable[[Path], Any],
    empty_result: Callable[[], _EditResultT],
    blocks_edit: Callable[[DRCViolation], bool],
    report: DRCReport,
    args: argparse.Namespace,
    pcb_path: Path,
    output_path: Path,
    violations: list,
    pass_number: int,
    earlier_saved: bool,
    label: str,
) -> _EditResultT:
    """Keep only the copper edits the saved board confirms (Issues #10667 / #10732).

    A repairer gates every edit before it is applied.  What its gates cannot
    see is judged here, on the saved board after its pours are refilled:
    ``kct check``'s rule set (with the mask assessment) and native DRC must
    report nothing new next to an edit's copper -- no error, and no new
    warning ``blocks_edit`` names -- and the edited nets' pads must stay in
    the groups they were in.  An edit that fails is put back
    (``repairer.veto``) and the finding's next legal path is planned in its
    place.  A re-check that cannot run, or a finding no edit owns, reverts
    every edit: an unverified edit is never kept.
    """
    result = empty_result()
    load_path = pcb_path
    if not args.dry_run and output_path.exists() and (pass_number > 1 or earlier_saved):
        load_path = output_path
    try:
        repairer = make_repairer(load_path)
    except Exception as e:
        print(f"Error during {label} repair: {e}", file=sys.stderr)
        for v in violations:
            nets = list(v.nets)
            witnesses = list(v.witnesses or ())
            site = v.locations[0] if label == "acute-branch" and v.locations else None
            result.skip(
                v.type_str,
                witnesses[0] if witnesses else "",
                nets[0] if nets else "",
                "recheck_unavailable",
                layer=site.layer if site else "",
                location=(site.x_mm, site.y_mm) if site else None,
            )
        return result
    planned: _EditResultT = repairer.plan(violations)
    result = replace(planned, unrepaired=[])
    if args.dry_run or not repairer.edits:
        result.unrepaired = list(planned.unrepaired)
        return result
    discarded: dict[FindingKey, str] = {}
    declined = {u.finding: u.reason for u in planned.unrepaired}
    try:
        with _with_project_rules(load_path, pcb_path, private=True) as candidate:
            baseline: DRCReport | None = report  # the detection run, same rule set
            if not (pass_number == 1 and not earlier_saved and not args.drc_report):
                baseline = _run_python_drc(
                    load_path,
                    manufacturer=args.mfr,
                    layers=args.layers,
                    project_pcb_path=pcb_path,
                    mask_copper=True,
                    guard_warnings=True,
                    copper_gap=True,
                )
            if baseline is None:
                raise RuntimeError("could not run the pre-edit rule set")
            has_zones = any(
                zone.find("keepout") is None for zone in repairer.pcb._sexp.find_all("zone")
            )
            edited_nets = {e.net_name for e in repairer.edits} | {
                n for v in violations for n in v.nets
            }
            pad_islands = (
                _mask_pad_islands(candidate, edited_nets) if not args.no_connectivity_check else {}
            )
            native_before = _mask_native_state(candidate)

            def revert(edit: Any, reason: str) -> None:
                for gone in repairer.veto(edit, reason):
                    # Edits dropped with it are planned again, not refused.
                    if gone.reason != "replanned":
                        discarded[gone.finding] = gone.reason

            verified_bytes: str | None = None
            for _attempt in range(_REDUNDANT_TXN_ROUNDS):
                if not repairer.edits:
                    break
                repairer.save(candidate)
                if has_zones:
                    from kicad_tools.cli.runner import run_refill_zones

                    refill = run_refill_zones(candidate, require_save=True)
                    if not refill.success:
                        raise RuntimeError(
                            f"could not persist refilled zone fills: {refill.stderr}"
                        )
                after = _run_python_drc(
                    candidate,
                    manufacturer=args.mfr,
                    layers=args.layers,
                    project_pcb_path=pcb_path,
                    mask_copper=True,
                    guard_warnings=True,
                    copper_gap=True,
                )
                if after is None or _mask_assessment_missing(after):
                    for edit in list(repairer.edits):
                        revert(edit, "recheck_unavailable")
                    break
                new = _new_errors(
                    [v for v in after.violations if blocks_edit(v)],
                    [v for v in baseline.violations if blocks_edit(v)],
                    _REDUNDANT_REACH_MM,
                    {},
                )
                vetoed = False
                widened = False
                for edit, reason, dangling in _redundant_offenders(new, repairer, candidate):
                    if edit not in repairer.edits:
                        continue
                    if (
                        reason == "new_track_dangling"
                        and edit.kind == "remove_covered"
                        and dangling
                        and repairer.widen(edit, dangling) is not None
                    ):
                        widened = True
                        continue
                    revert(edit, reason)
                    vetoed = True
                if repairer.edits:
                    native_after = _mask_native_state(candidate)
                    if native_after.opens > native_before.opens:
                        for edit in list(repairer.edits):
                            revert(edit, "native_open")
                        vetoed = True
                    elif (native_after.errors - native_before.errors).total():
                        for edit, reason in _redundant_native_offenders(
                            native_after, native_before, repairer
                        ):
                            if edit in repairer.edits:
                                revert(edit, reason)
                                vetoed = True
                lost = _split_mask_nets(pad_islands, candidate) if pad_islands else set()
                for edit in list(repairer.edits):
                    if edit.net_name in lost:
                        revert(edit, "pad_connection_lost")
                        vetoed = True
                if not vetoed and not widened:
                    verified_bytes = candidate.read_text()
                    break
                # The findings put back get their chain's next legal path; when
                # surviving edits remain, the next round must still save and
                # verify them even if replanning adds nothing new.
                if vetoed:
                    again = repairer.plan(violations)
                    declined = {u.finding: u.reason for u in again.unrepaired}
                if not repairer.edits:
                    break
            if verified_bytes is not None:
                atomic_write_text(output_path, verified_bytes)
            elif repairer.edits:
                # Round limit exhausted before the surviving edits were
                # verified on disk: never publish unverified bytes.
                for edit in list(repairer.edits):
                    discarded.setdefault(edit.finding, "round_limit_exceeded")
                repairer.reset()
    except Exception as e:
        print(f"Error during {label} repair: {e}", file=sys.stderr)
        for edit in list(repairer.edits):
            discarded[edit.finding] = "recheck_unavailable"
        repairer.reset()
    result.edits = list(repairer.edits)
    # One line per finding the final board still carries: the veto its last
    # path received, else why the plan had no path for it.  A finding whose
    # first path was vetoed and whose next path was kept is repaired.
    result.unrepaired = repairer.remaining_findings(declined | discarded)
    result.total = max(result.total, result.repaired + len(result.unrepaired))
    return result


def _redundant_native_offenders(
    after: _MaskNativeState, before: _MaskNativeState, repairer: RedundantCopperRepairer
) -> list[tuple[Any, str]]:
    """``(edit, reason)`` for the native errors an edit's own copper carries."""
    keys: Counter[tuple[str, str, tuple[str, ...]]] = after.errors - before.errors
    offenders: list[tuple[Any, str]] = []
    for (type_str, _rule, item_uuids), count in keys.items():
        named = [edit for edit in repairer.edits if edit.uuids & set(item_uuids)]
        if not named:
            return [(edit, "new_drc_error") for edit in repairer.edits]
        offenders.extend((edit, f"new_{type_str}") for edit in named for _ in range(count))
    return offenders


class _ElbowGapCheck:
    """Check proposed conductor gaps against the saved board's native mask measurements."""

    def __init__(self, result: MaskRepairResult) -> None:
        self.required = {
            (a.pad_uuid, a.uuid): a.minimum_mask_gap_mm
            for a in result.actions
            if isinstance(a, MaskNudgeAction) and a.minimum_mask_gap_mm is not None
        }
        self.missed: set[str] = set()

    def check(self, assessments: list[MaskCopperAssessment]) -> None:
        if not assessments or any(assessment.coverage != "complete" for assessment in assessments):
            self.missed.update(uid for _pad, uid in self.required)
            return
        for assessment in assessments:
            for measurement in assessment.measurements:
                uid = measurement.conductor_uuid
                for opening in measurement.opening_uuids:
                    gap = self.required.get((opening, uid))
                    if gap is not None and measurement.clearance_mm < gap - 1e-9:
                        self.missed.add(uid)


def _action_finding_persists(
    action, violations: list[DRCViolation], parents: dict[str, str]
) -> bool:
    """Whether the finding an action was made for still names its conductor.

    A pour relief edits one pad of a zone (issue #10664), so for it only an
    error on that pad counts; every other action owns its whole conductor.
    An escape straightening (issue #10822) owns the via it moved and the
    reused leg the reported segment became, so an error naming either counts.
    """
    persisting = _persisting_mask_conductors(violations, parents)
    if isinstance(action, MaskEscapeAction):
        owned = {action.uuid, *(uuid for _kind, uuid, *_ in action.points)}
        return bool(owned & persisting)
    if action.uuid not in persisting:
        return False
    if isinstance(action, MaskPourReliefAction):
        return action.pad_uuid in _persisting_mask_openings(violations, action.uuid)
    return True


def _verify_mask_actions(
    result: MaskRepairResult,
    report: DRCReport,
    args: argparse.Namespace,
    pcb_path: Path,
    candidate: Path,
    pad_islands: dict[str, list[frozenset]],
    *,
    lost_contacts: set[str] | None = None,
    lost_planes: set[str] | frozenset[str] = frozenset(),
    guard_baseline: DRCReport | None = None,
    creepage_before: Path | None = None,
    pass_number: int = 1,
) -> None:
    """Undo a grouped move if its saved geometry fails the mask, clearance or pad checks."""
    gaps = _ElbowGapCheck(result)
    after = _run_python_drc(
        candidate,
        manufacturer=args.mfr,
        layers=args.layers,
        project_pcb_path=pcb_path,
        mask_copper=True,
        guard_warnings=guard_baseline is not None,
        elbow_gaps=gaps,
    )
    if _mask_assessment_missing(after, require_coverage=guard_baseline is not None):
        if guard_baseline is not None:
            raise _MaskAssessmentFailed(
                "could not complete the mask assessment of the proposed board"
            )
        after = None
    parents = _split_parent_map(result.actions)
    new_keys = (
        _new_mask_keys(
            guard_baseline or report,
            after,
            guard_warnings=guard_baseline is not None,
            split_parents=parents,
        )
        if after is not None
        else set()
    )
    unattributed_mask_finding = guard_baseline is not None and any(
        not any(_mask_action_touches(act, set(key)) for act in result.actions) for key in new_keys
    )
    touched = {u for key in new_keys for u in key}
    regressed = (
        _moves_with_new_errors(
            after=after,
            actions=result.actions,
            output_path=candidate,
            pcb_path=pcb_path,
            args=args,
            baseline=guard_baseline,
        )
        if after is not None
        else set()
    )

    disconnected = _split_mask_nets(pad_islands, candidate) if pad_islands else set()
    disconnected.update(lost_contacts or ())
    # A refill can split another net's pour. No action on that net can be
    # individually undone, so discard the private candidate as a whole.
    disconnected_other_nets = disconnected - {
        net for act in result.actions for net in _mask_action_nets(act)
    }
    if disconnected_other_nets:
        raise _MaskPadConnectionLost(
            f"repair disconnected copper on {', '.join(sorted(disconnected_other_nets))}"
        )
    worse_nets = (
        args.creepage.compare(
            creepage_before.read_text(), candidate.read_text(), f"pass {pass_number}"
        )
        if creepage_before is not None
        else set()
    )
    keep = []
    revert = []
    for act in result.actions:
        if after is None:
            revert.append((act, "recheck_unavailable"))
        elif act.uuid in lost_planes:
            # The refilled plane no longer reaches the relocated via; put the
            # via and both original legs back before any other grading.
            revert.append((act, "plane_contact_lost"))
        elif _mask_action_nets(act) & disconnected:
            revert.append((act, "pad_connection_lost"))
        elif unattributed_mask_finding or _mask_action_touches(act, touched):
            revert.append((act, "new_mask_finding"))
        elif _action_finding_persists(act, after.violations, parents):
            revert.append((act, "finding_not_cleared"))
        elif act.uuid in gaps.missed:
            revert.append((act, "mask_margin_not_met"))
        elif act.uuid in regressed:
            revert.append((act, "new_drc_error"))
        elif _mask_action_nets(act) & worse_nets:
            revert.append((act, "creepage_worse"))
        else:
            keep.append(act)
    if revert:
        undo = MaskCopperRepairer(candidate)
        # Reverse application order: a grouped edit that dragged a shared
        # endpoint after an earlier action only rolls back last-applied-first
        # (issue #9958).
        for act, reason in reversed(revert):
            if not undo.undo_action(act):
                raise RuntimeError(f"could not revert mask recentre {act.uuid!r}")
            result.unrepaired.append(MaskUnrepaired(reason=reason, uuid=act.uuid))
        undo.save(candidate)
        result.actions = keep
        result.repaired = len(keep)


def _count_connected_nets(pcb_path: Path) -> int:
    """Return the number of fully connected nets, or -1 on error.

    Uses :class:`~kicad_tools.validate.connectivity.ConnectivityValidator`
    to perform the check.  Returns ``-1`` when the validator cannot be
    imported or raises an exception so that callers can treat the result
    as "unknown" and skip rollback logic.
    """
    try:
        from kicad_tools.validate.connectivity import ConnectivityValidator

        validator = ConnectivityValidator(pcb_path)
        result = validator.validate()
        return result.connected_nets
    except Exception:
        return -1


def _connectivity_report(pcb_path: Path):
    """Return the full :class:`ConnectivityResult` for a PCB, or ``None``.

    Used by the granular rollback path in addition to
    :func:`_count_connected_nets`: the count alone is enough to *decide*
    whether to roll back, but the per-net ``issues`` list is required to
    attribute the regression to specific nets and identify the offending
    nudges.  Returning ``None`` on failure lets callers transparently
    fall back to the bulk-snapshot rollback.
    """
    try:
        from kicad_tools.validate.connectivity import ConnectivityValidator

        validator = ConnectivityValidator(pcb_path)
        return validator.validate()
    except Exception:
        return None


def _regressed_nets(baseline, after) -> set[str]:
    """Compute the set of nets that regressed between two ConnectivityResults.

    A net is "regressed" if it was fully connected (no issue) in the
    ``baseline`` result but is broken (has an entry in ``issues``) in the
    ``after`` result.  Only issues that count as unconnected (errors) are
    considered: a lone fill island warning does not break a net (Issues
    #6487 / #6495), so one appearing after a nudge is not a regression.
    Returns an empty set when either argument is ``None`` -- callers treat
    that as "no per-net attribution available" and fall back to a bulk
    rollback.
    """
    if baseline is None or after is None:
        return set()
    baseline_broken = {i.net_name for i in baseline.unconnected if i.net_name}
    after_broken = {i.net_name for i in after.unconnected if i.net_name}
    return after_broken - baseline_broken


def _attempt_granular_rollback(
    *,
    output_path: Path,
    clearance_result: RepairResult,
    drill_result: DrillRepairResult,
    regressed: set[str],
    snapshot: bytes,
    pass_number: int,
    mask_result: MaskRepairResult | None = None,
    copper_result: CopperGapResult | None = None,
    redundant_result: RedundantCopperResult | None = None,
    acute_result: AcuteBranchResult | None = None,
) -> tuple[bool, int, list[str]]:
    """Revert only the nudges that touched a regressed net.

    Returns a 3-tuple ``(reverted_all, kept_count, reverted_uuids)``:

    * ``reverted_all`` is ``True`` when every nudge was reverted (a true
      full rollback, e.g. all nudges touched a regressed net or
      attribution returned an empty offender set so the safety-net
      fallback fired).
    * ``kept_count`` is the number of nudges that remained applied
      (``repaired_this_pass`` minus the reverted subset).
    * ``reverted_uuids`` lists the UUIDs of nudges that were reverted via
      the per-nudge undo path so the renderer can tag them
      ``(reverted)``.

    The function never re-routes the board: it edits the live S-exp tree
    in memory and rewrites the file in a single ``save`` call, satisfying
    the O(1)-extra-routing performance guard documented in the issue.

    Falls back to the bulk-snapshot restore (and reports
    ``reverted_all=True``) on any failure: empty ``regressed`` set, every
    nudge implicated, per-nudge undo returning ``False``, or an exception
    during the in-place edit.  In every fallback case the caller sees the
    legacy "revert all" semantics.
    """
    nudges = list(clearance_result.nudges)
    actions = list(drill_result.actions)
    mask_actions = list(mask_result.actions) if mask_result is not None else []
    copper_actions = list(copper_result.actions) if copper_result is not None else []
    redundant_edits = list(redundant_result.edits) if redundant_result is not None else []
    acute_edits = list(acute_result.edits) if acute_result is not None else []
    total = (
        len(nudges)
        + len(actions)
        + len(mask_actions)
        + len(copper_actions)
        + len(redundant_edits)
        + len(acute_edits)
    )

    # No nudges were applied this pass -- nothing to do.
    if total == 0:
        return (False, 0, [])

    # Redundant-copper and acute-branch edits are verified as one saved board;
    # never leave them half-reverted on a connectivity regression.
    if redundant_edits or acute_edits:
        output_path.write_bytes(snapshot)
        return (True, 0, [])

    # Identify offenders by net_name membership.
    offending_nudges = [n for n in nudges if n.net_name in regressed]
    offending_actions = [a for a in actions if a.net_name in regressed]
    offending_mask = [a for a in mask_actions if _mask_action_nets(a) & regressed]
    offending_copper = [a for a in copper_actions if a.net_name in regressed]
    offender_count = (
        len(offending_nudges) + len(offending_actions) + len(offending_mask) + len(offending_copper)
    )

    # If we cannot attribute the regression to any specific nudge (e.g.
    # empty regressed set, or no net_name match), fall back to a bulk
    # restore.  This preserves the legacy "revert all" semantics whenever
    # the granular path can't make a confident decision.
    if offender_count == 0:
        output_path.write_bytes(snapshot)
        return (True, 0, [])

    # If *every* nudge is implicated, the granular path degenerates to
    # the legacy bulk-rollback.  Skip the per-nudge edits and just
    # restore the snapshot -- this is the cheapest and safest path.
    if offender_count == total:
        output_path.write_bytes(snapshot)
        return (True, 0, [])

    # Per-nudge undo on a freshly-loaded document so the edits are
    # written atomically.  Apply clearance undos first, save, then load
    # the saved tree to apply drill undos on top.  Any failure triggers
    # the bulk fallback so we never leave the file half-reverted.
    try:
        from kicad_tools.drc.repair_clearance import ClearanceRepairer
        from kicad_tools.drc.repair_drill_clearance import DrillClearanceRepairer

        reverted_uuids: list[str] = []

        if offending_nudges:
            clearance_repairer = ClearanceRepairer(output_path)
            for nudge in offending_nudges:
                ok = clearance_repairer._undo_nudge(nudge)
                if not ok:
                    raise RuntimeError(
                        f"per-nudge undo failed for {nudge.object_type} "
                        f"uuid={nudge.uuid!r} on net {nudge.net_name!r}"
                    )
                reverted_uuids.append(nudge.uuid)
            clearance_repairer.save(output_path)

        if offending_actions:
            drill_repairer = DrillClearanceRepairer(output_path)
            for act in offending_actions:
                ok = drill_repairer.undo_action(act)
                if not ok:
                    raise RuntimeError(
                        f"per-action undo failed for {act.action} via "
                        f"uuid={act.uuid!r} on net {act.net_name!r}"
                    )
                reverted_uuids.append(act.uuid)
            drill_repairer.save(output_path)

        if offending_mask:
            mask_repairer = MaskCopperRepairer(output_path)
            for mask_act in offending_mask:
                if not mask_repairer.undo_action(mask_act):
                    raise RuntimeError(
                        f"per-action undo failed for mask recentre uuid={mask_act.uuid!r} "
                        f"on net {mask_act.net_name!r}"
                    )
                reverted_uuids.append(mask_act.uuid)
            mask_repairer.save(output_path)

        if offending_copper:
            copper_repairer = CopperGapRepairer(output_path)
            for copper_act in offending_copper:
                if not copper_repairer.undo_move(copper_act):
                    raise RuntimeError(
                        f"per-action undo failed for copper-gap move uuid={copper_act.uuid!r} "
                        f"on net {copper_act.net_name!r}"
                    )
                reverted_uuids.append(copper_act.uuid)
            copper_repairer.save(output_path)

        # Repairs are counted per violation, not per nudge (a moved track can
        # clear several pairs, and a pair can be cleared by a neighbour's
        # move -- Issue #6434), so subtract the reverted nudges from the
        # repaired count rather than from the nudge count.
        mask_repaired = mask_result.repaired if mask_result is not None else 0
        copper_repaired = copper_result.repaired if copper_result is not None else 0
        kept = max(
            0,
            clearance_result.repaired
            + drill_result.repaired
            + mask_repaired
            + copper_repaired
            - offender_count,
        )
        return (False, kept, reverted_uuids)

    except Exception as e:
        # Fall back to bulk restore on any failure.
        print(
            f"Warning: pass {pass_number} per-nudge rollback failed "
            f"({e}); falling back to bulk snapshot restore.",
            file=sys.stderr,
        )
        output_path.write_bytes(snapshot)
        return (True, 0, [])


def _waived_report_indices(report_path: Path, violation_count: int) -> set[int]:
    """Indices of ``kct check`` JSON findings marked waived (Issue #9326).

    The report file is the source of truth: ``_parse_kct_check_json``
    deliberately leaves ``DRCViolation.waived`` false so a re-parsed finding
    stays severity-keyed for the ``kct audit`` manufacturing gate (Issue
    #4417).  Positional matching is safe because that parser emits exactly
    one violation per JSON entry; when the counts disagree (another schema,
    or unparseable content) nothing is matched and the report is used as-is.
    """
    try:
        data = json.loads(report_path.read_text())
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    items = data.get("violations")
    if not isinstance(items, list) or len(items) != violation_count:
        return set()
    return {i for i, item in enumerate(items) if isinstance(item, dict) and item.get("waived")}


def _get_drc_report(
    drc_report_path: str | None,
    pcb_path: Path,
    manufacturer: str = "jlcpcb",
    layers: int | None = None,
) -> DRCReport | None:
    """Load or generate a DRC report.

    Resolution order:
    1. If ``--drc-report`` is given, load the file directly.
    2. If kicad-cli is available, run it and parse the resulting report.
    3. Fall back to the pure-Python ``DRCChecker`` so that segment-to-via
       violations are detected even without kicad-cli installed.

    ``manufacturer`` and ``layers`` (from ``--mfr`` / ``--layers``) are only
    consumed by the pure-Python fallback path (case 3). When a report is
    supplied or kicad-cli runs DRC, the clearance targets come from those
    sources instead.
    """
    if drc_report_path:
        report_path = Path(drc_report_path)
        if not report_path.exists():
            print(f"Error: DRC report not found: {report_path}", file=sys.stderr)
            return None
        try:
            report = DRCReport.load(report_path)
        except Exception as e:
            print(f"Error loading DRC report: {e}", file=sys.stderr)
            return None
        # Issue #9326: a ``kct check`` JSON report marks waived findings with
        # a per-finding ``waived`` flag; those findings must not become
        # repair targets (the no-report path already drops waived results --
        # see ``_run_python_drc``).  The flag is read from the report file
        # itself, not from ``DRCViolation.waived``: the shared parser keeps
        # ``waived`` false on re-parse so severity-keyed consumers (the
        # ``kct audit`` manufacturing gate, Issue #4417) still block on it.
        # Reports without the flag are unchanged.
        waived_idx = _waived_report_indices(report_path, len(report.violations))
        if waived_idx:
            report.violations = [v for i, v in enumerate(report.violations) if i not in waived_idx]
            print(
                f"Skipping {len(waived_idx)} waived finding(s) from the DRC report "
                f"(waivers are not repair targets).",
                file=sys.stderr,
            )
        return report

    # Try to run DRC using kicad-cli
    try:
        from kicad_tools.cli.runner import run_drc

        kicad_cli = _kicad_cli_path()
        if kicad_cli:
            print(f"Running DRC (kicad-cli) on: {pcb_path.name}", file=sys.stderr)
            # Issue #6431: the same flags as the fleet's DRC gate, so fix-drc
            # sees every track error and current zone fills.
            drc_result = run_drc(pcb_path, all_track_errors=True, refill_zones=True)
            if not drc_result.success:
                print(f"Error running DRC: {drc_result.stderr}", file=sys.stderr)
                return None

            report = DRCReport.load(drc_result.output_path)
            if drc_result.output_path:
                drc_result.output_path.unlink(missing_ok=True)
            return report
    except ImportError:
        pass

    # Fall back to the pure-Python DRC checker
    return _run_python_drc(pcb_path, manufacturer=manufacturer, layers=layers)


def _board_gap_policy(pcb, manufacturer, layers):
    from kicad_tools.cli.check_cmd import (
        _named_construction,
        _resolve_fab_gap_policy,
        stackup_copper_oz,
    )

    outer, inner = stackup_copper_oz(pcb)
    return outer, _resolve_fab_gap_policy(
        manufacturer,
        layers,
        outer,
        inner,
        outer if outer is not None else 1.0,
        len(pcb.copper_layers),
        construction=_named_construction(pcb, manufacturer),
    )


def _run_python_drc(
    pcb_path: Path,
    manufacturer: str = "jlcpcb",
    layers: int | None = None,
    project_pcb_path: Path | None = None,
    mask_copper: bool = False,
    copper_gap: bool = False,
    elbow_gaps: _ElbowGapCheck | None = None,
    guard_warnings: bool = False,
) -> DRCReport | None:
    """Run ``kct check``'s rule set and convert the results into a DRCReport.

    Issue #6431: this used to call ``DRCChecker.check_all()`` with no
    net-class map and no board path, so the path-dependent rules -- notably
    ``netclass_clearance_copper``, which reads the project's netclasses --
    never ran, and a board with live class violations re-checked clean.  It
    now builds the exact rule set ``kct check --mfr <manufacturer>`` uses
    (:func:`kicad_tools.cli.check_cmd.build_check_rule_set`) and runs it
    through the CLI's own dispatch.

    Waived findings are dropped. Unrepairable advisories (topology findings,
    declaration gaps) are retained only for the guarded comparison.

    Args:
        pcb_path: The board whose copper is checked.
        manufacturer: Manufacturer profile (``--mfr``).
        layers: Copper-layer count (``--layers``); ``None`` uses the board's.
        project_pcb_path: The board whose sidecars define the rules
            (``.kicad_pro``, ``net_class_map.json``, ...).  Defaults to
            ``pcb_path``; pass the *input* board when checking a repaired
            copy written elsewhere with ``--output``.
        mask_copper: Engage ``mask_to_copper`` with the manufacturer's default
            policy, as ``kct check --mfr`` does (Issue #9334).  Off by default:
            the assessment runs kicad-cli twice and fix-drc only needs it when
            mask findings are in scope.
        guard_warnings: Include topology advisories and graded fab-view gaps in
            the before/after population used by the guarded mask repair.
        copper_gap: Resolve the stackup's fab-view gap bands onto the checker
            so ``physical_copper_gap`` is severity-graded, as ``kct check``
            does (Issue #9332).  Off by default: without bands the gap pass
            fails closed to an ``info`` finding, which is what out-of-scope
            re-checks want.
    """
    try:
        from kicad_tools.cli.check_cmd import build_check_rule_set, run_check_rule_set
        from kicad_tools.drc.compat import drc_results_to_report
        from kicad_tools.manufacturers.base import conservative_hole_spacing
        from kicad_tools.schema.pcb import PCB

        project = Path(project_pcb_path) if project_pcb_path is not None else Path(pcb_path)
        pcb = PCB.load(pcb_path)
        rule_set = build_check_rule_set(project, manufacturer=manufacturer, layers=layers, pcb=pcb)
        # Issue #11983: repairs keep the hole-to-hole design margin, both when
        # finding pairs to separate and when guarding a moved via.
        rule_set.checker.design_rules = conservative_hole_spacing(rule_set.checker.design_rules)
        stock_mask_request = None
        if mask_copper:
            request = default_request_for_manufacturer(rule_set.manufacturer)
            if (
                request is not None
                and request.policy is not None
                and elbow_gaps
                and elbow_gaps.required
            ):
                policy = request.policy
                measure_mask_gap_mm = max(elbow_gaps.required.values())
                # The private repair re-check must measure up to an explicit
                # elbow gap even beyond the usual advisory range. Its error
                # clearance and the stock manufacturer's policy stay intact.
                if measure_mask_gap_mm > (policy.warning_clearance_mm or policy.clearance_mm):
                    stock_mask_request = request
                    request = replace(
                        request, policy=replace(policy, warning_clearance_mm=measure_mask_gap_mm)
                    )
            rule_set.checker.mask_copper_request = request
        if copper_gap or guard_warnings:
            outer, policy = _board_gap_policy(pcb, rule_set.manufacturer, layers)
            rule_set.checker.fab_view = rule_set.manufacturer == "jlcpcb"
            rule_set.checker.fab_view_copper_oz = outer
            rule_set.checker.fab_view_gap_policy = policy
        results = run_check_rule_set(rule_set)
        if elbow_gaps and elbow_gaps.required:
            # Use the physical observations before waiver and severity filtering.
            elbow_gaps.check(results.mask_copper_assessments)
        if (
            guard_warnings
            and stock_mask_request is not None
            and not any(v.rule_id == "mask_to_copper_incomplete" for v in results.violations)
        ):
            # An explicit elbow margin can reach beyond the manufacturer's
            # warning band. Its extra measurements only check that elbow;
            # compare warnings on the same policy that produced the baseline.
            rule_set.checker.mask_copper_request = stock_mask_request
            results = run_check_rule_set(rule_set)
        # The ordinary repairer only needs repairable rules. The guarded
        # comparison also needs topology and fab-gap findings the nightly grades.
        results.violations = [
            v
            for v in results.violations
            if (guard_warnings or v.rule_id not in _UNREPAIRABLE_TOPOLOGY_RULE_IDS)
            and not getattr(v, "waived", False)
        ]

        return drc_results_to_report(results, pcb_path)

    except Exception as e:
        print(f"Error running pure-Python DRC: {e}", file=sys.stderr)
        print(
            "Provide a DRC report with --drc-report, or install KiCad 8.",
            file=sys.stderr,
        )
        return None


def _print_results(
    pass_results: list[PassResult],
    output_format: str,
    dry_run: bool,
    max_displacement: float,
    max_passes: int = 1,
    recheck: Recheck | None = None,
    creepage: MaskCreepageAudit | None = None,
) -> None:
    """Print combined repair results."""
    if output_format == "json":
        _print_json(
            pass_results, dry_run, max_displacement, max_passes, recheck=recheck, creepage=creepage
        )
    elif output_format == "summary":
        _print_summary(pass_results, dry_run, recheck=recheck)
    else:
        _print_text(pass_results, dry_run, max_displacement, recheck=recheck)
    if creepage and output_format != "json":
        creepage.print_findings()


def _violation_line(violation: DRCViolation) -> str:
    items = " <-> ".join(violation.items) if violation.items else "(no items)"
    return f"{violation.message} -- {items}"


def _recheck_dict(recheck: Recheck, errors_before: int) -> dict:
    """JSON form of the re-check (Issue #6431)."""
    return {
        "ran": recheck.ran,
        "clean": recheck.clean,
        "errors_before": errors_before,
        "errors_after": recheck.remaining,
        "engines": [
            {
                "engine": e.engine,
                "ran": e.ran,
                "targeted_errors": len(e.targeted_errors),
                "targeted_warnings": len(e.targeted_warnings),
                "other_errors": e.other_errors,
                "note": e.note,
            }
            for e in recheck.engines
        ],
        "remaining": [
            {
                "engine": e.engine,
                "type": v.type_str,
                "message": v.message,
                "items": list(v.items),
                "nets": list(v.nets),
                "required_mm": v.required_value_mm,
                "actual_mm": v.actual_value_mm,
            }
            for e in recheck.engines
            for v in e.targeted_errors
        ],
        "remaining_warnings": [
            {
                "engine": e.engine,
                "type": v.type_str,
                "message": v.message,
                "nets": list(v.nets),
            }
            for e in recheck.engines
            for v in e.targeted_warnings
        ],
    }


def _print_json(
    pass_results: list[PassResult],
    dry_run: bool,
    max_displacement: float,
    max_passes: int = 1,
    recheck: Recheck | None = None,
    creepage: MaskCreepageAudit | None = None,
) -> None:
    """Print results as JSON."""
    # Aggregate totals from the last pass for backward-compatible top-level keys
    last = pass_results[-1] if pass_results else None
    clearance_result = last.clearance_result if last else RepairResult()
    drill_result = last.drill_result if last else DrillRepairResult()
    mask_result = last.mask_result if last else MaskRepairResult()
    copper_result = last.copper_result if last else CopperGapResult()
    redundant_result = last.redundant_result if last else RedundantCopperResult()
    acute_result = last.acute_result if last else AcuteBranchResult()

    # Compute overall totals across all passes
    total_repaired_all = sum(p.repaired for p in pass_results)

    # Issue #2839: when the final pass was rolled back, the per-result
    # ``repaired`` counters still reflect the pre-rollback (work-attempted)
    # counts, but the effective number of changes to the PCB is 0.  Use the
    # per-PassResult ``repaired`` (which is already zeroed on rollback) so
    # the JSON ``total_repaired`` agrees with the rolled-back state, and
    # surface ``clearance.repaired`` / ``drill_clearance.repaired`` the
    # same way for consistency.
    rolled_back = bool(last.connectivity_rolled_back) if last is not None else False
    partial_rolled_back = bool(last.connectivity_partial_rollback) if last is not None else False
    reverted_uuids = set(last.reverted_uuids) if last is not None else set()

    # Per-category reverted counts (for partial rollback): count nudges /
    # actions whose UUID is in the reverted set.  The repairer-side
    # counters (``RepairResult.repaired`` etc.) still reflect the
    # pre-rollback total; subtracting the reverted count gives the
    # effective post-rollback count.
    clearance_reverted = sum(1 for n in clearance_result.nudges if n.uuid in reverted_uuids)
    drill_reverted = sum(1 for a in drill_result.actions if a.uuid in reverted_uuids)
    mask_reverted = sum(1 for a in mask_result.actions if a.uuid in reverted_uuids)
    copper_reverted = sum(1 for a in copper_result.actions if a.uuid in reverted_uuids)

    # For single-pass (or backward compat), use the single-pass totals
    if len(pass_results) == 1:
        total_violations = (
            clearance_result.total_violations
            + drill_result.total_violations
            + mask_result.total_violations
            + copper_result.total_violations
            + redundant_result.total
            + acute_result.total
        )
        if rolled_back:
            total_repaired = 0
        elif partial_rolled_back:
            total_repaired = (
                (clearance_result.repaired - clearance_reverted)
                + (drill_result.repaired - drill_reverted)
                + (mask_result.repaired - mask_reverted)
                + (copper_result.repaired - copper_reverted)
                + redundant_result.repaired
                + acute_result.repaired
            )
        else:
            total_repaired = (
                clearance_result.repaired
                + drill_result.repaired
                + mask_result.repaired
                + copper_result.repaired
                + redundant_result.repaired
                + acute_result.repaired
            )
    else:
        # Multi-pass: first pass had the original count; total repaired is cumulative
        first = pass_results[0]
        total_violations = first.violations_before
        total_repaired = total_repaired_all

    # Non-targeted violations (detected but not repairable by fix-drc)
    non_targeted = last.non_targeted_count if last else 0

    # Effective per-category repaired counts (zeroed on full rollback,
    # decremented by the reverted subset on partial rollback so the JSON
    # summary agrees with the text output and the exit code).
    if rolled_back:
        effective_clearance_repaired = 0
        effective_drill_repaired = 0
        effective_mask_repaired = 0
        effective_copper_repaired = 0
    elif partial_rolled_back:
        effective_clearance_repaired = clearance_result.repaired - clearance_reverted
        effective_drill_repaired = drill_result.repaired - drill_reverted
        effective_mask_repaired = mask_result.repaired - mask_reverted
        effective_copper_repaired = copper_result.repaired - copper_reverted
    else:
        effective_clearance_repaired = clearance_result.repaired
        effective_drill_repaired = drill_result.repaired
        effective_mask_repaired = mask_result.repaired
        effective_copper_repaired = copper_result.repaired
    effective_redundant_repaired = 0 if rolled_back else redundant_result.repaired
    effective_acute_repaired = 0 if rolled_back else acute_result.repaired

    data: dict = {
        "dry_run": dry_run,
        "max_displacement_mm": max_displacement,
        "total_violations": total_violations,
        "total_repaired": total_repaired,
        "non_targeted_violations": non_targeted,
        "clearance": {
            "violations": clearance_result.total_violations,
            "repaired": effective_clearance_repaired,
            "relocated_vias": clearance_result.relocated_vias,
            "endpoint_nudges": clearance_result.endpoint_nudges,
            "removed_zero_length": clearance_result.removed_zero_length,
            "local_rerouted": clearance_result.local_rerouted,
            "cluster_rerouted": clearance_result.cluster_rerouted,
            "skipped": {
                "no_location": clearance_result.skipped_no_location,
                "no_delta": clearance_result.skipped_no_delta,
                "exceeds_max": clearance_result.skipped_exceeds_max,
                "infeasible": clearance_result.skipped_infeasible,
                "not_cleared": clearance_result.skipped_not_cleared,
                "no_local_route": clearance_result.skipped_no_local_route,
            },
            "unrepaired": [u.to_dict() for u in clearance_result.unrepaired],
            "nudges": [
                {
                    "object_type": n.object_type,
                    "x": n.x,
                    "y": n.y,
                    "net_name": n.net_name,
                    "displacement_mm": round(n.displacement_mm, 4),
                    "old_clearance_mm": round(n.old_clearance_mm, 4),
                    "new_clearance_mm": round(n.new_clearance_mm, 4),
                    "reverted": (bool(rolled_back) or (n.uuid in reverted_uuids)),
                }
                for n in clearance_result.nudges
            ],
        },
        "drill_clearance": {
            "violations": drill_result.total_violations,
            "repaired": effective_drill_repaired,
            "deduplicated": drill_result.deduplicated,
            "slid": drill_result.slid,
            "skipped": {
                "no_location": drill_result.skipped_no_location,
                "no_delta": drill_result.skipped_no_delta,
                "exceeds_max": drill_result.skipped_exceeds_max,
                "infeasible": drill_result.skipped_infeasible,
            },
            "actions": [
                {
                    "action": a.action,
                    "via_x": a.via_x,
                    "via_y": a.via_y,
                    "net_name": a.net_name,
                    "displacement_mm": round(a.displacement_mm, 4),
                    "detail": a.detail,
                    "reverted": (bool(rolled_back) or (a.uuid in reverted_uuids)),
                }
                for a in drill_result.actions
            ],
        },
        "mask_copper": {
            "violations": mask_result.total_violations,
            "repaired": effective_mask_repaired,
            "actions": [
                {
                    "action": a.action,
                    "segment_uuid": a.uuid,
                    "pad": a.pad_ref,
                    "net_name": a.net_name,
                    "layer": a.layer,
                    "from": [a.old_x, a.old_y],
                    "to": [a.new_x, a.new_y],
                    "displacement_mm": round(a.displacement_mm, 4),
                    "connections": len(getattr(a, "added_segments", ())) + len(a.bends),
                    "reverted": (bool(rolled_back) or (a.uuid in reverted_uuids)),
                    # An escape straightening (issue #10822) reports the via it
                    # moved and both original legs beside the common fields.
                    **(
                        {
                            "via_uuid": a.uuid,
                            "segments": list(a.segments),
                            "plane_zones": list(a.plane_zones),
                        }
                        if isinstance(a, MaskEscapeAction)
                        else {}
                    ),
                }
                for a in mask_result.actions
            ],
            "unrepaired": [u.to_dict() for u in mask_result.unrepaired],
        },
        "copper_gap": {
            "violations": copper_result.total_violations,
            "repaired": effective_copper_repaired,
            "snapped_to_pad": copper_result.snapped_to_pad,
            "snapped_to_track": copper_result.snapped_to_track,
            "opened": copper_result.opened,
            "rewritten_shelves": copper_result.rewritten_shelves,
            "actions": [
                {
                    "action": a.action,
                    "via_uuid": a.uuid,
                    "net_name": a.net_name,
                    "from": [a.via_x, a.via_y],
                    "to": [a.new_x, a.new_y],
                    "displacement_mm": round(a.displacement_mm, 4),
                    "detail": a.detail,
                    "reverted": (bool(rolled_back) or (a.uuid in reverted_uuids)),
                    **({"shelf": a.shelf.to_dict()} if a.shelf is not None else {}),
                }
                for a in copper_result.actions
            ],
            "unrepaired": [u.to_dict() for u in copper_result.unrepaired],
        },
        "redundant_copper": {
            "violations": redundant_result.total,
            "repaired": effective_redundant_repaired,
            "by_rule": redundant_result.by_rule(),
            "edits": [e.to_dict() for e in redundant_result.edits],
            "unrepaired": [u.to_dict() for u in redundant_result.unrepaired],
        },
        "acute_branch": {
            "violations": acute_result.total,
            "repaired": effective_acute_repaired,
            "by_rule": acute_result.by_rule(),
            "edits": [e.to_dict() for e in acute_result.edits],
            "unrepaired": [u.to_dict() for u in acute_result.unrepaired],
        },
    }

    # Add connectivity_check section when any pass has connectivity data
    has_connectivity_data = any(
        p.connectivity_before is not None or p.connectivity_after is not None for p in pass_results
    )
    if has_connectivity_data:
        data["connectivity_check"] = {
            "passes": [
                {
                    "pass": p.pass_number,
                    "connected_nets_before": p.connectivity_before,
                    "connected_nets_after": p.connectivity_after,
                    "rolled_back": p.connectivity_rolled_back,
                    "partial_rollback": p.connectivity_partial_rollback,
                    "reverted_uuids": list(p.reverted_uuids),
                }
                for p in pass_results
                if p.connectivity_before is not None or p.connectivity_after is not None
            ],
        }

    # Add passes array only when the user requested multi-pass mode
    if max_passes > 1:
        data["passes"] = [
            {
                "pass": p.pass_number,
                "violations_before": p.violations_before,
                "repaired": p.repaired,
                "violations_after": p.violations_after,
                **(
                    {"connectivity_rolled_back": p.connectivity_rolled_back}
                    if p.connectivity_before is not None
                    else {}
                ),
            }
            for p in pass_results
        ]

    if recheck is not None:
        data["recheck"] = _recheck_dict(
            recheck, pass_results[0].violations_before if pass_results else 0
        )

    if creepage:
        data["creepage"] = creepage.report()
    print(json.dumps(data, indent=2))


def _print_summary(
    pass_results: list[PassResult],
    dry_run: bool,
    recheck: Recheck | None = None,
) -> None:
    """Print a compact summary."""
    action = "Would repair" if dry_run else "Repaired"
    last = pass_results[-1] if pass_results else None
    non_targeted = last.non_targeted_count if last else 0

    if len(pass_results) <= 1:
        # Single-pass: backward-compatible output
        clearance_result = last.clearance_result if last else RepairResult()
        drill_result = last.drill_result if last else DrillRepairResult()
        mask_result = last.mask_result if last else MaskRepairResult()
        copper_result = last.copper_result if last else CopperGapResult()
        redundant_result = last.redundant_result if last else RedundantCopperResult()
        acute_result = last.acute_result if last else AcuteBranchResult()
        total_violations = (
            clearance_result.total_violations
            + drill_result.total_violations
            + mask_result.total_violations
            + copper_result.total_violations
            + redundant_result.total
            + acute_result.total
        )

        # Issue #2851: when a rollback occurred (full or partial), the
        # underlying ``RepairResult.repaired`` still counts the
        # pre-rollback work; subtract the reverted subset so the
        # ``Repaired N/M`` headline matches the on-disk state.
        rolled_back = bool(last.connectivity_rolled_back) if last is not None else False
        partial_rolled_back = (
            bool(last.connectivity_partial_rollback) if last is not None else False
        )
        reverted_uuids = set(last.reverted_uuids) if last is not None else set()
        clearance_reverted = sum(1 for n in clearance_result.nudges if n.uuid in reverted_uuids)
        drill_reverted = sum(1 for a in drill_result.actions if a.uuid in reverted_uuids)
        mask_reverted = sum(1 for a in mask_result.actions if a.uuid in reverted_uuids)
        copper_reverted = sum(1 for a in copper_result.actions if a.uuid in reverted_uuids)

        if rolled_back:
            total_repaired = 0
            clearance_repaired = 0
            drill_repaired = 0
            mask_repaired = 0
            copper_repaired = 0
            redundant_repaired = 0
            acute_repaired = 0
        elif partial_rolled_back:
            clearance_repaired = clearance_result.repaired - clearance_reverted
            drill_repaired = drill_result.repaired - drill_reverted
            mask_repaired = mask_result.repaired - mask_reverted
            copper_repaired = copper_result.repaired - copper_reverted
            redundant_repaired = redundant_result.repaired
            acute_repaired = acute_result.repaired
            total_repaired = (
                clearance_repaired
                + drill_repaired
                + mask_repaired
                + copper_repaired
                + redundant_repaired
                + acute_repaired
            )
        else:
            clearance_repaired = clearance_result.repaired
            drill_repaired = drill_result.repaired
            mask_repaired = mask_result.repaired
            copper_repaired = copper_result.repaired
            redundant_repaired = redundant_result.repaired
            acute_repaired = acute_result.repaired
            total_repaired = (
                clearance_repaired
                + drill_repaired
                + mask_repaired
                + copper_repaired
                + redundant_repaired
                + acute_repaired
            )

        print(f"{action} {total_repaired}/{total_violations} DRC violations")
        if clearance_result.total_violations > 0:
            print(f"  Clearance: {clearance_repaired}/{clearance_result.total_violations}")
        if drill_result.total_violations > 0:
            print(f"  Drill clearance: {drill_repaired}/{drill_result.total_violations}")
        if mask_result.total_violations > 0:
            print(f"  Mask-to-copper: {mask_repaired}/{mask_result.total_violations}")
        if copper_result.total_violations > 0:
            print(f"  Copper gap (same-net): {copper_repaired}/{copper_result.total_violations}")
        if redundant_result.total > 0:
            print(f"  Redundant copper: {redundant_repaired}/{redundant_result.total}")
        if acute_result.total > 0:
            print(f"  Acute branch: {acute_repaired}/{acute_result.total}")
    else:
        # Multi-pass: per-pass progress
        total_repaired_all = sum(p.repaired for p in pass_results)
        first_violations = pass_results[0].violations_before
        print(f"{action} {total_repaired_all}/{first_violations} DRC violations")
        for p in pass_results:
            if p.converged:
                print(
                    f"  Pass {p.pass_number}: {p.violations_before} -> "
                    f"{p.violations_before} (converged)"
                )
            else:
                print(
                    f"  Pass {p.pass_number}: {p.violations_before} -> "
                    f"{p.violations_after} (-{p.repaired})"
                )

    if non_targeted > 0:
        print(f"  Non-repairable: {non_targeted} (edge clearance, dimension, silkscreen, etc.)")
    if recheck is not None:
        if not recheck.ran:
            print("  Re-check: could not run -- success NOT verified")
        else:
            engines = ", ".join(
                f"{e.engine} {len(e.targeted_errors)}" for e in recheck.engines if e.ran
            )
            print(f"  Re-check: {recheck.remaining} violation(s) remain ({engines})")


def _print_text(
    pass_results: list[PassResult],
    dry_run: bool,
    max_displacement: float,
    recheck: Recheck | None = None,
) -> None:
    """Print detailed text output."""
    # Aggregate across all passes
    total_repaired_all = sum(p.repaired for p in pass_results)
    first_violations = pass_results[0].violations_before if pass_results else 0
    last = pass_results[-1] if pass_results else None
    clearance_result = last.clearance_result if last else RepairResult()
    drill_result = last.drill_result if last else DrillRepairResult()
    mask_result = last.mask_result if last else MaskRepairResult()
    copper_result = last.copper_result if last else CopperGapResult()
    redundant_result = last.redundant_result if last else RedundantCopperResult()
    acute_result = last.acute_result if last else AcuteBranchResult()
    action = "Would repair" if dry_run else "Repaired"

    # Issue #2839: when the final pass was rolled back due to a connectivity
    # regression, ``clearance_result.nudges`` / ``drill_result.actions`` still
    # contain the *pre-rollback* lists.  Printing them verbatim contradicts the
    # ``Repaired 0/N`` summary line (which reflects the rolled-back count).
    # We use the rolled_back flag to render the section in a self-consistent
    # way: header shows ``0/total (rolled back)`` and each listed nudge gets a
    # ``(reverted)`` suffix so the user can still see *what would have been
    # changed* without contradicting the summary.
    #
    # Issue #2851: when only a *subset* of nudges is rolled back (granular
    # path), only those entries get the ``(reverted)`` tag; the others
    # remain plain so the user can see the work that survived.
    rolled_back = bool(last.connectivity_rolled_back) if last is not None else False
    partial_rolled_back = bool(last.connectivity_partial_rollback) if last is not None else False
    reverted_uuids = set(last.reverted_uuids) if last is not None else set()

    def _is_reverted(uuid: str) -> bool:
        if rolled_back:
            return True
        if partial_rolled_back and uuid in reverted_uuids:
            return True
        return False

    # Per-category reverted counts (for partial rollback).
    clearance_reverted_count = sum(1 for n in clearance_result.nudges if n.uuid in reverted_uuids)
    drill_reverted_count = sum(1 for a in drill_result.actions if a.uuid in reverted_uuids)
    mask_reverted_count = sum(1 for a in mask_result.actions if a.uuid in reverted_uuids)
    copper_reverted_count = sum(1 for a in copper_result.actions if a.uuid in reverted_uuids)

    print(f"\n{'=' * 60}")
    print("DRC VIOLATION REPAIR")
    print(f"{'=' * 60}")
    print(f"Max displacement: {max_displacement}mm")
    print(f"Mode: {'DRY RUN' if dry_run else 'APPLY'}")

    if len(pass_results) > 1:
        # Multi-pass progress lines
        for p in pass_results:
            if p.converged:
                print(
                    f"  Pass {p.pass_number}: {p.violations_before} -> "
                    f"{p.violations_before} (converged)"
                )
            else:
                print(
                    f"  Pass {p.pass_number}: {p.violations_before} -> "
                    f"{p.violations_after} (-{p.repaired})"
                )

    total_violations = first_violations
    total_repaired = total_repaired_all
    summary_suffix = ""
    if rolled_back:
        summary_suffix = " (rolled back -- connectivity regression)"
    elif partial_rolled_back:
        total_reverted = (
            clearance_reverted_count
            + drill_reverted_count
            + mask_reverted_count
            + copper_reverted_count
        )
        summary_suffix = (
            f" (partial rollback -- {total_reverted} nudge(s) reverted on regressed nets)"
        )
    print(f"\n{action} {total_repaired}/{total_violations} violations{summary_suffix}")
    if (rolled_back or partial_rolled_back) and last is not None:
        before = last.connectivity_before
        after = last.connectivity_after
        if before is not None and after is not None:
            if rolled_back:
                print(
                    f"  Connectivity: {before} -> {after} connected nets; "
                    f"nudges reverted to preserve connectivity."
                )
            else:
                print(
                    f"  Connectivity: {before} -> {after} connected nets after granular rollback."
                )

    if clearance_result.total_violations > 0:
        print(f"\n{'-' * 60}")
        # When rolled back, the *effective* repaired count is 0 even though
        # ``clearance_result.repaired`` still reflects the pre-rollback total
        # (the rollback happens after the repairer returns).  Report 0/total
        # here so the header agrees with the ``Repaired 0/N`` summary.
        if rolled_back:
            effective_repaired = 0
            header_suffix = " (reverted)"
        elif partial_rolled_back:
            effective_repaired = clearance_result.repaired - clearance_reverted_count
            header_suffix = (
                f" ({clearance_reverted_count} reverted)" if clearance_reverted_count > 0 else ""
            )
        else:
            effective_repaired = clearance_result.repaired
            header_suffix = ""
        print(f"CLEARANCE: {effective_repaired}/{clearance_result.total_violations}{header_suffix}")
        if clearance_result.nudges:
            for nudge in clearance_result.nudges[:5]:
                nudge_suffix = " (reverted)" if _is_reverted(nudge.uuid) else ""
                print(f"  [{nudge.object_type.upper()}] {nudge.net_name}{nudge_suffix}")
                print(f"    at ({nudge.x:.4f}, {nudge.y:.4f}) -> {nudge.displacement_mm:.4f}mm")
            if len(clearance_result.nudges) > 5:
                print(f"  ... and {len(clearance_result.nudges) - 5} more")
        if clearance_result.unrepaired:
            print(f"  Not repaired ({len(clearance_result.unrepaired)}):")
            for pair in clearance_result.unrepaired[:10]:
                print(f"    {pair}")
            if len(clearance_result.unrepaired) > 10:
                print(f"    ... and {len(clearance_result.unrepaired) - 10} more")

    if drill_result.total_violations > 0:
        print(f"\n{'-' * 60}")
        if rolled_back:
            effective_drill_repaired = 0
            drill_header_suffix = " (reverted)"
        elif partial_rolled_back:
            effective_drill_repaired = drill_result.repaired - drill_reverted_count
            drill_header_suffix = (
                f" ({drill_reverted_count} reverted)" if drill_reverted_count > 0 else ""
            )
        else:
            effective_drill_repaired = drill_result.repaired
            drill_header_suffix = ""
        print(
            f"DRILL CLEARANCE: {effective_drill_repaired}/{drill_result.total_violations}"
            f"{drill_header_suffix}"
        )
        if not rolled_back:
            if drill_result.deduplicated > 0:
                print(f"  De-duplicated: {drill_result.deduplicated}")
            if drill_result.slid > 0:
                print(f"  Slid apart: {drill_result.slid}")
        if drill_result.actions:
            for act in drill_result.actions[:5]:
                action_suffix = " (reverted)" if _is_reverted(act.uuid) else ""
                print(f"  [{act.action.upper()}] {act.net_name}{action_suffix}")
                print(f"    at ({act.via_x:.4f}, {act.via_y:.4f}) - {act.detail}")
            if len(drill_result.actions) > 5:
                print(f"  ... and {len(drill_result.actions) - 5} more")

    if mask_result.total_violations > 0:
        print(f"\n{'-' * 60}")
        if rolled_back:
            effective_mask_repaired = 0
            mask_header_suffix = " (reverted)"
        elif partial_rolled_back:
            effective_mask_repaired = mask_result.repaired - mask_reverted_count
            mask_header_suffix = (
                f" ({mask_reverted_count} reverted)" if mask_reverted_count > 0 else ""
            )
        else:
            effective_mask_repaired = mask_result.repaired
            mask_header_suffix = ""
        print(
            f"MASK-TO-COPPER: {effective_mask_repaired}/{mask_result.total_violations}"
            f"{mask_header_suffix}"
        )
        for mask_act in mask_result.actions[:5]:
            mask_suffix = " (reverted)" if _is_reverted(mask_act.uuid) else ""
            print(
                f"  [{mask_act.action.upper()}] {mask_act.net_name} pad {mask_act.pad_ref}{mask_suffix}"
            )
            print(
                f"    ({mask_act.old_x:.4f}, {mask_act.old_y:.4f}) -> "
                f"({mask_act.new_x:.4f}, {mask_act.new_y:.4f}) "
                f"{mask_act.displacement_mm:.4f}mm"
            )
            if isinstance(mask_act, MaskEscapeAction):
                print(
                    f"    via {mask_act.uuid}; segments {', '.join(mask_act.segments)} "
                    "-> one straight escape"
                )
        if len(mask_result.actions) > 5:
            print(f"  ... and {len(mask_result.actions) - 5} more")
        if mask_result.unrepaired:
            reasons: dict[str, int] = {}
            for item in mask_result.unrepaired:
                reasons[item.reason] = reasons.get(item.reason, 0) + 1
            print(f"  Not repaired ({len(mask_result.unrepaired)}):")
            for reason, count in sorted(reasons.items(), key=lambda kv: -kv[1]):
                print(f"    {reason}: {count}")

    if copper_result.total_violations > 0:
        print(f"\n{'-' * 60}")
        if rolled_back:
            effective_copper_repaired = 0
            copper_header_suffix = " (reverted)"
        elif partial_rolled_back:
            effective_copper_repaired = copper_result.repaired - copper_reverted_count
            copper_header_suffix = (
                f" ({copper_reverted_count} reverted)" if copper_reverted_count > 0 else ""
            )
        else:
            effective_copper_repaired = copper_result.repaired
            copper_header_suffix = ""
        print(
            f"COPPER GAP (same-net): {effective_copper_repaired}"
            f"/{copper_result.total_violations}{copper_header_suffix}"
        )
        for copper_act in copper_result.actions[:5]:
            copper_suffix = " (reverted)" if _is_reverted(copper_act.uuid) else ""
            print(f"  [{copper_act.action.upper()}] {copper_act.net_name}{copper_suffix}")
            print(
                f"    ({copper_act.via_x:.4f}, {copper_act.via_y:.4f}) -> "
                f"({copper_act.new_x:.4f}, {copper_act.new_y:.4f}) - {copper_act.detail}"
            )
        if len(copper_result.actions) > 5:
            print(f"  ... and {len(copper_result.actions) - 5} more")
        if copper_result.unrepaired:
            copper_reasons: dict[str, int] = {}
            for copper_item in copper_result.unrepaired:
                copper_reasons[copper_item.reason] = copper_reasons.get(copper_item.reason, 0) + 1
            print(f"  Not repaired ({len(copper_result.unrepaired)}):")
            for reason, count in sorted(copper_reasons.items(), key=lambda kv: -kv[1]):
                print(f"    {reason}: {count}")

    if redundant_result.total > 0:
        print(f"\n{'-' * 60}")
        effective_redundant = 0 if rolled_back else redundant_result.repaired
        suffix = " (reverted)" if rolled_back else ""
        print(f"REDUNDANT COPPER: {effective_redundant}/{redundant_result.total}{suffix}")
        for edit in redundant_result.edits[:5]:
            print(f"  [{edit.kind.upper()}] {edit.net_name} {edit.layer}: {edit.detail}")
        if len(redundant_result.edits) > 5:
            print(f"  ... and {len(redundant_result.edits) - 5} more")
        if redundant_result.unrepaired:
            redundant_reasons: dict[str, int] = {}
            for redundant_item in redundant_result.unrepaired:
                redundant_reasons[redundant_item.reason] = (
                    redundant_reasons.get(redundant_item.reason, 0) + 1
                )
            print(f"  Not repaired ({len(redundant_result.unrepaired)}):")
            for reason, count in sorted(redundant_reasons.items(), key=lambda kv: -kv[1]):
                print(f"    {reason}: {count}")

    if acute_result.total > 0:
        print(f"\n{'-' * 60}")
        effective_acute = 0 if rolled_back else acute_result.repaired
        suffix = " (reverted)" if rolled_back else ""
        print(f"ACUTE BRANCH: {effective_acute}/{acute_result.total}{suffix}")
        for edit in acute_result.edits[:5]:
            print(f"  [{edit.kind.upper()}] {edit.net_name} {edit.layer}: {edit.detail}")
        if len(acute_result.edits) > 5:
            print(f"  ... and {len(acute_result.edits) - 5} more")
        if acute_result.unrepaired:
            acute_reasons: dict[str, int] = {}
            for acute_item in acute_result.unrepaired:
                acute_reasons[acute_item.reason] = acute_reasons.get(acute_item.reason, 0) + 1
            print(f"  Not repaired ({len(acute_result.unrepaired)}):")
            for reason, count in sorted(acute_reasons.items(), key=lambda kv: -kv[1]):
                print(f"    {reason}: {count}")

    # Show skipped totals
    total_skipped = (
        clearance_result.skipped_exceeds_max
        + clearance_result.skipped_infeasible
        + clearance_result.skipped_not_cleared
        + clearance_result.skipped_no_location
        + clearance_result.skipped_no_delta
        + drill_result.skipped_exceeds_max
        + drill_result.skipped_infeasible
        + drill_result.skipped_no_location
        + drill_result.skipped_no_delta
    )
    if total_skipped > 0:
        print(f"\n{'-' * 60}")
        print(f"SKIPPED ({total_skipped}):")
        exceeds = clearance_result.skipped_exceeds_max + drill_result.skipped_exceeds_max
        infeasible = clearance_result.skipped_infeasible + drill_result.skipped_infeasible
        not_cleared = clearance_result.skipped_not_cleared
        no_loc = clearance_result.skipped_no_location + drill_result.skipped_no_location
        no_delta = clearance_result.skipped_no_delta + drill_result.skipped_no_delta
        if exceeds > 0:
            print(f"  Exceeds max displacement: {exceeds}")
        if infeasible > 0:
            print(f"  Infeasible: {infeasible}")
        if not_cleared > 0:
            print(f"  Not cleared after re-measuring: {not_cleared}")
        if no_loc > 0:
            print(f"  No location info: {no_loc}")
        if no_delta > 0:
            print(f"  No clearance delta info: {no_delta}")

    print(f"\n{'=' * 60}")

    # Non-targeted (non-repairable) violations
    non_targeted = last.non_targeted_count if last else 0

    if recheck is not None:
        _print_recheck_text(
            recheck,
            max(non_targeted, recheck.other_errors),
            max_displacement,
            repaired_any=total_repaired_all > 0,
        )
        return

    # Dry run: nothing changed, so nothing could be re-checked.  The counts
    # are the repairer's own (re-measured) predictions.
    remaining = first_violations - total_repaired_all
    if dry_run:
        print("Dry run: predictions only -- the board was not modified or re-checked.")
        print(f"Targeted findings without a proposed repair: {remaining}")
        if non_targeted:
            print(f"Findings outside the repair targets: {non_targeted}")
        if clearance_result.skipped_exceeds_max + drill_result.skipped_exceeds_max > 0:
            print(f"    Try increasing --max-displacement (currently {max_displacement}mm)")
        return

    if remaining <= 0 and non_targeted == 0:
        print("All violations repaired!")
    elif remaining <= 0 and non_targeted > 0:
        print("All repairable violations repaired!")
        print(
            f"{non_targeted} non-repairable violation(s) remain "
            f"(edge clearance, dimension, silkscreen, etc.)"
        )
    else:
        total_remaining = remaining + non_targeted
        print(f"{total_remaining} violation(s) remain:")
        if remaining > 0:
            print(f"  Repairable (not yet fixed): {remaining}")
            if clearance_result.skipped_exceeds_max + drill_result.skipped_exceeds_max > 0:
                print(f"    Try increasing --max-displacement (currently {max_displacement}mm)")
        if non_targeted > 0:
            print(f"  Non-repairable: {non_targeted} (edge clearance, dimension, silkscreen, etc.)")


def _print_recheck_text(
    recheck: Recheck, non_targeted: int, max_displacement: float, repaired_any: bool = True
) -> None:
    """Final verdict from the post-repair re-check (Issue #6431)."""
    print("RE-CHECK (repaired board)")
    for engine in recheck.engines:
        if engine.ran:
            print(
                f"  {engine.engine}: {len(engine.targeted_errors)} targeted error(s), "
                f"{len(engine.targeted_warnings)} targeted warning(s), "
                f"{engine.other_errors} other error(s)"
            )
        else:
            print(f"  {engine.engine}: not run ({engine.note})")
    print()

    if not recheck.ran:
        print("Could not re-check the repaired board -- success is NOT verified.")
        return
    if recheck.clean and not repaired_any:
        print(
            "Nothing was repaired; the re-check finds no targeted violation "
            "(the DRC report may be stale)."
        )
        if non_targeted > 0:
            print(f"{non_targeted} non-repairable violation(s) remain.")
        return
    if recheck.clean and non_targeted == 0:
        print("All violations repaired!")
        return
    if recheck.clean:
        print("All repairable violations repaired!")
        print(
            f"{non_targeted} non-repairable violation(s) remain "
            f"(edge clearance, dimension, silkscreen, etc.)"
        )
        return
    print(f"{recheck.remaining} violation(s) remain unrepaired:")
    for engine in recheck.engines:
        for violation in engine.targeted_errors[:15]:
            print(f"  [{engine.engine}] {_violation_line(violation)}")
        if len(engine.targeted_errors) > 15:
            print(f"  [{engine.engine}] ... and {len(engine.targeted_errors) - 15} more")
        for violation in engine.targeted_warnings[:15]:
            print(f"  [{engine.engine}] {_violation_line(violation)}")
        if len(engine.targeted_warnings) > 15:
            print(f"  [{engine.engine}] ... and {len(engine.targeted_warnings) - 15} more")
    if non_targeted > 0:
        print(f"  Non-repairable: {non_targeted} (edge clearance, dimension, silkscreen, etc.)")


if __name__ == "__main__":
    sys.exit(main())
