#!/usr/bin/env python3
"""Automated ERC violation repair - inserts PWR_FLAG and no-connect markers.

This command repairs common ERC violations:
- power_pin_not_driven: inserts a PWR_FLAG symbol on the undriven power pin
- pin_not_connected: inserts no-connect marker at the pin position

Usage:
    kct fix-erc board.kicad_sch --erc-report board-erc.json
    kct fix-erc board.kicad_sch --erc-report board-erc.json --dry-run
    kct fix-erc board.kicad_sch
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kicad_tools.schematic.models import Schematic, Wire


@dataclass
class FixAction:
    """A single fix action applied to the schematic."""

    violation_type: str
    action: str  # "insert_pwr_flag", "insert_no_connect", or "remove_wire"
    x: float
    y: float
    description: str


@dataclass
class FixERCResult:
    """Result of the fix-erc operation."""

    total_violations: int = 0
    pwr_flag_inserted: int = 0
    no_connect_inserted: int = 0
    wires_removed: int = 0
    skipped_unknown: int = 0
    skipped_duplicate: int = 0
    skipped_no_target: int = 0
    actions: list[FixAction] = field(default_factory=list)

    @property
    def total_fixed(self) -> int:
        """Total number of fixes applied."""
        return self.pwr_flag_inserted + self.no_connect_inserted + self.wires_removed

    @property
    def total_skipped(self) -> int:
        """Total number of violations skipped."""
        return self.skipped_unknown + self.skipped_duplicate


def main(argv: list[str] | None = None) -> int:
    """Main entry point for fix-erc command."""
    parser = argparse.ArgumentParser(
        prog="kicad-tools fix-erc",
        description="Automated ERC violation repair",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Repair all auto-fixable ERC violations
    kct fix-erc board.kicad_sch --erc-report board-erc.json

    # Preview changes without modifying the schematic
    kct fix-erc board.kicad_sch --erc-report board-erc.json --dry-run

    # Run ERC automatically (requires kicad-cli)
    kct fix-erc board.kicad_sch
        """,
    )
    parser.add_argument("schematic", help="Path to .kicad_sch file")
    parser.add_argument(
        "--erc-report",
        help="Path to existing ERC report (.rpt or .json). If not provided, requires kicad-cli.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying files",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json", "summary"],
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress output (for scripting)",
    )

    args = parser.parse_args(argv)

    # Validate input file
    sch_path = Path(args.schematic)
    if not sch_path.exists():
        print(f"Error: Schematic file not found: {sch_path}", file=sys.stderr)
        return 1

    if sch_path.suffix.lower() != ".kicad_sch":
        print(f"Error: Expected .kicad_sch file, got: {sch_path.suffix}", file=sys.stderr)
        return 1

    # Load ERC report
    report = _get_erc_report(args.erc_report, sch_path)
    if report is None:
        return 1

    # Apply fixes
    result = _apply_fixes(sch_path, report, dry_run=args.dry_run, quiet=args.quiet)

    # Print results
    if not args.quiet:
        _print_results(result, args.format, args.dry_run)

    # Exit code: 0 when all targeted violations are fixed; non-zero when any remain.
    # skipped_duplicate violations count as resolved (dedup prevents inserting twice at the
    # same position), so subtract them from the outstanding count.
    remaining = result.total_violations - result.total_fixed - result.skipped_duplicate
    if result.total_violations == 0:
        return 0
    return 0 if remaining == 0 else 1


def _get_erc_report(erc_report_path: str | None, sch_path: Path):
    """Load or generate an ERC report."""
    from kicad_tools.erc.report import ERCReport

    if erc_report_path:
        report_path = Path(erc_report_path)
        if not report_path.exists():
            print(f"Error: ERC report not found: {report_path}", file=sys.stderr)
            return None
        try:
            return ERCReport.load(report_path)
        except Exception as e:
            print(f"Error loading ERC report: {e}", file=sys.stderr)
            return None

    # Try to run ERC using kicad-cli
    try:
        from kicad_tools.cli.runner import find_kicad_cli, run_erc

        kicad_cli = find_kicad_cli()
        if kicad_cli:
            print(f"Running ERC on: {sch_path.name}", file=sys.stderr)
            erc_result = run_erc(sch_path, kicad_cli=kicad_cli)
            if not erc_result.success:
                print(f"Error running ERC: {erc_result.stderr}", file=sys.stderr)
                return None

            report = ERCReport.load(erc_result.output_path)
            if erc_result.output_path:
                erc_result.output_path.unlink(missing_ok=True)
            return report
    except ImportError:
        pass

    print(
        "Error: No ERC report provided and kicad-cli not found.\n"
        "Provide a report with --erc-report, or install KiCad 8.",
        file=sys.stderr,
    )
    return None


_ROOT_SHEETS = frozenset(("", "/"))
_POSITION_TOLERANCE_MM = 0.01


def _on_this_sheet(violation) -> bool:
    """Whether a violation belongs to the schematic file being repaired."""
    return violation.sheet in _ROOT_SHEETS


def _same_position(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return abs(a[0] - b[0]) <= _POSITION_TOLERANCE_MM and abs(a[1] - b[1]) <= _POSITION_TOLERANCE_MM


class _RepairTargets:
    """What the schematic holds at a position: pin ends, wire ends, no-connects.

    Pin ends are collected once; wires and no-connects are read live because
    the repairs applied during a run remove the former and add the latter.
    """

    def __init__(self, sch: Schematic) -> None:
        self._sch = sch
        self._pin_ends: list[tuple[float, float]] = []
        self._power_pin_ends: list[tuple[float, float]] = []
        for sym in sch.symbols:
            for pin in sym.symbol_def.pins:
                if pin.unit not in (0, sym.unit):
                    continue
                end = sym.pin_position(pin.number, digits=6)
                self._pin_ends.append(end)
                if pin.pin_type == "power_in":
                    self._power_pin_ends.append(end)
        self._pin_ends.extend((pwr.x, pwr.y) for pwr in sch.power_symbols)
        # A PWR_FLAG declares a driver rather than an undriven input.
        self._power_pin_ends.extend(
            (pwr.x, pwr.y) for pwr in sch.power_symbols if not pwr.is_power_flag
        )

    def pin_end_at(self, x: float, y: float) -> bool:
        """Whether a symbol pin ends at (x, y)."""
        return self.pin_position_at(x, y) is not None

    @staticmethod
    def _matching_end(
        ends: list[tuple[float, float]], position: tuple[float, float]
    ) -> tuple[float, float] | None:
        # Prefer exact matches; a rounded report must identify a unique endpoint.
        if position in ends:
            return position
        matches = {end for end in ends if _same_position(end, position)}
        return next(iter(matches)) if len(matches) == 1 else None

    def pin_position_at(self, x: float, y: float) -> tuple[float, float] | None:
        return self._matching_end(self._pin_ends, (x, y))

    def power_pin_end_at(self, x: float, y: float) -> tuple[float, float] | None:
        """The end of the power-input pin that ends at (x, y), if any."""
        return self._matching_end(self._power_pin_ends, (x, y))

    def wire_ends_at(self, x: float, y: float) -> list[Wire]:
        """The wires still on the schematic with an end at (x, y)."""
        return self._sch.find_wires(endpoint=(x, y))

    def no_connect_at(self, x: float, y: float) -> bool:
        """Whether a no-connect marker already sits at (x, y)."""
        return any(_same_position((nc.x, nc.y), (x, y)) for nc in self._sch.no_connects)


def _apply_fixes(sch_path: Path, report, *, dry_run: bool, quiet: bool) -> FixERCResult:
    """Apply ERC fixes to the schematic.

    Handles:
    - power_pin_not_driven: insert PWR_FLAG at the undriven power pin's end
    - pin_not_connected: insert no-connect marker at pin position
    - wire_dangling / unconnected_wire_endpoint: remove the wire at the violation pos
    - unknown/other types: skip with warning

    A violation is repaired only when the report places it on this sheet and
    the schematic holds the object the repair targets there: a power-input
    pin end for a PWR_FLAG, an unconnected pin end for a no-connect marker, a
    wire end for a wire removal.  Anything else is left untouched and counted
    in ``skipped_no_target`` (violations that stay unfixed), so a report with
    unusable positions never edits the file (issue #11811).  A dry run runs
    the same checks and plans the same repairs without writing.
    """
    from kicad_tools.erc.violation import ERCViolationType

    result = FixERCResult()

    # Classify violations
    pwr_violations = report.by_type(ERCViolationType.POWER_PIN_NOT_DRIVEN)
    nc_violations = report.by_type(ERCViolationType.PIN_NOT_CONNECTED)
    wire_dangling_violations = report.by_type(ERCViolationType.WIRE_DANGLING)
    unconnected_wire_violations = report.by_type(ERCViolationType.UNCONNECTED_WIRE_ENDPOINT)
    wire_violations = wire_dangling_violations + unconnected_wire_violations

    # Count unknown/unhandled types
    handled_types = {
        ERCViolationType.POWER_PIN_NOT_DRIVEN,
        ERCViolationType.PIN_NOT_CONNECTED,
        ERCViolationType.WIRE_DANGLING,
        ERCViolationType.UNCONNECTED_WIRE_ENDPOINT,
    }
    all_violations = [v for v in report.violations if not v.excluded]
    unhandled = [v for v in all_violations if v.type not in handled_types]
    unknown_violations = [v for v in unhandled if v.type == ERCViolationType.UNKNOWN]

    result.total_violations = len(pwr_violations) + len(nc_violations) + len(wire_violations)
    result.skipped_unknown = len(unknown_violations)

    if result.total_violations == 0:
        if not quiet:
            if unknown_violations:
                for v in unknown_violations:
                    print(
                        f"Warning: Skipping UNKNOWN violation type '{v.type_str}': {v.description}",
                        file=sys.stderr,
                    )
            print("No auto-fixable ERC violations found. Nothing to fix.")
        return result

    from kicad_tools.schematic.models import Schematic

    sch = Schematic.load(sch_path)
    targets = _RepairTargets(sch)

    # Warn about unknown violations
    for v in unknown_violations:
        if not quiet:
            print(
                f"Warning: Skipping UNKNOWN violation type '{v.type_str}': {v.description}",
                file=sys.stderr,
            )

    # Track positions to avoid inserting duplicates at the same location.  A
    # PWR_FLAG already on the sheet counts, so a stale report adds nothing.
    pwr_flag_positions: set[tuple[float, float]] = {
        (pwr.x, pwr.y) for pwr in sch.power_symbols if pwr.is_power_flag
    }
    no_connect_positions: set[tuple[float, float]] = set()

    # Fix power_pin_not_driven: insert PWR_FLAG on the undriven power pin's end.
    # A PWR_FLAG pin ends at the flag's own position, so it joins a net only
    # where that position is a point of it (issue #11840).
    for v in pwr_violations:
        position = v.position
        anchor = (
            targets.power_pin_end_at(*position)
            if _on_this_sheet(v) and position is not None
            else None
        )
        if anchor is None:
            result.skipped_no_target += 1
            continue

        pwr_x, pwr_y = anchor
        if anchor in pwr_flag_positions:
            result.skipped_duplicate += 1
            continue

        pwr_flag_positions.add(anchor)

        if not dry_run:
            sch.add_pwr_flag(pwr_x, pwr_y, snap=False)

        result.pwr_flag_inserted += 1
        result.actions.append(
            FixAction(
                violation_type="power_pin_not_driven",
                action="insert_pwr_flag",
                x=pwr_x,
                y=pwr_y,
                description=v.description,
            )
        )

    # Fix pin_not_connected: insert no-connect marker at the pin position
    for v in nc_violations:
        position = v.position
        if not _on_this_sheet(v) or position is None:
            result.skipped_no_target += 1
            continue

        # A no-connect marker on a flag's pin causes no_connect_connected.
        # A flag can drive an otherwise open pin without clearing
        # pin_not_connected in native ERC, so leave that finding unresolved.
        if targets.pin_position_at(*position) in pwr_flag_positions:
            result.skipped_no_target += 1
            continue

        nc_x, nc_y = position
        pos_key = (round(nc_x, 2), round(nc_y, 2))

        if pos_key in no_connect_positions:
            result.skipped_duplicate += 1
            continue

        if not targets.pin_end_at(nc_x, nc_y) or targets.wire_ends_at(nc_x, nc_y):
            result.skipped_no_target += 1
            continue

        if targets.no_connect_at(nc_x, nc_y):
            result.skipped_duplicate += 1
            continue

        no_connect_positions.add(pos_key)

        if not dry_run:
            sch.add_no_connect(nc_x, nc_y)

        result.no_connect_inserted += 1
        result.actions.append(
            FixAction(
                violation_type="pin_not_connected",
                action="insert_no_connect",
                x=nc_x,
                y=nc_y,
                description=v.description,
            )
        )

    # Fix wire_dangling / unconnected_wire_endpoint: remove the wires at the violation positions
    gone_wires: list[Wire] = []
    gone_wire_ends: list[tuple[float, float]] = []
    for v in wire_violations:
        positions = v.positions
        if not _on_this_sheet(v) or not positions:
            result.skipped_no_target += 1
            continue

        wires: list[Wire] = []
        for wx, wy in positions:
            for wire in targets.wire_ends_at(wx, wy):
                if not any(wire is seen for seen in (*gone_wires, *wires)):
                    wires.append(wire)

        if not wires:
            if any(
                _same_position(end, position) for position in positions for end in gone_wire_ends
            ):
                result.skipped_duplicate += 1
            else:
                result.skipped_no_target += 1
            continue

        for wire in wires:
            gone_wires.append(wire)
            gone_wire_ends.extend([(wire.x1, wire.y1), (wire.x2, wire.y2)])
            if not dry_run:
                sch.remove_wire(wire)

        result.wires_removed += 1
        result.actions.append(
            FixAction(
                violation_type=v.type_str,
                action="remove_wire",
                x=positions[0][0],
                y=positions[0][1],
                description=v.description,
            )
        )

    # Save modified schematic
    if not dry_run and result.total_fixed > 0:
        sch.write(sch_path)

    return result


def _print_results(result: FixERCResult, output_format: str, dry_run: bool) -> None:
    """Print fix results."""
    if output_format == "json":
        _print_json(result, dry_run)
    elif output_format == "summary":
        _print_summary(result, dry_run)
    else:
        _print_text(result, dry_run)


def _print_json(result: FixERCResult, dry_run: bool) -> None:
    """Print results as JSON."""
    data = {
        "dry_run": dry_run,
        "total_violations": result.total_violations,
        "total_fixed": result.total_fixed,
        "pwr_flag_inserted": result.pwr_flag_inserted,
        "no_connect_inserted": result.no_connect_inserted,
        "wires_removed": result.wires_removed,
        "skipped_unknown": result.skipped_unknown,
        "skipped_duplicate": result.skipped_duplicate,
        "skipped_no_target": result.skipped_no_target,
        "actions": [
            {
                "violation_type": a.violation_type,
                "action": a.action,
                "x": a.x,
                "y": a.y,
                "description": a.description,
            }
            for a in result.actions
        ],
    }
    print(json.dumps(data, indent=2))


def _print_summary(result: FixERCResult, dry_run: bool) -> None:
    """Print a compact summary."""
    action = "Would fix" if dry_run else "Fixed"
    print(f"{action} {result.total_fixed}/{result.total_violations} ERC violations")
    if result.pwr_flag_inserted > 0:
        print(f"  PWR_FLAG inserted: {result.pwr_flag_inserted}")
    if result.no_connect_inserted > 0:
        print(f"  No-connect markers: {result.no_connect_inserted}")
    if result.wires_removed > 0:
        print(f"  Dangling wires removed: {result.wires_removed}")
    if result.skipped_unknown > 0:
        print(f"  Skipped (unknown type): {result.skipped_unknown}")
    if result.skipped_duplicate > 0:
        print(f"  Skipped (duplicate position): {result.skipped_duplicate}")
    if result.skipped_no_target > 0:
        print(f"  No repair target in this schematic: {result.skipped_no_target}")


def _print_text(result: FixERCResult, dry_run: bool) -> None:
    """Print detailed text output."""
    action = "Would fix" if dry_run else "Fixed"

    print(f"\n{'=' * 60}")
    print("ERC VIOLATION REPAIR")
    print(f"{'=' * 60}")
    print(f"Mode: {'DRY RUN' if dry_run else 'APPLY'}")

    print(f"\n{action} {result.total_fixed}/{result.total_violations} violations")

    if result.pwr_flag_inserted > 0:
        print(f"\n{'-' * 60}")
        print(f"PWR_FLAG INSERTIONS: {result.pwr_flag_inserted}")
        for a in result.actions:
            if a.action == "insert_pwr_flag":
                print(f"  at ({a.x:.2f}, {a.y:.2f}): {a.description}")

    if result.no_connect_inserted > 0:
        print(f"\n{'-' * 60}")
        print(f"NO-CONNECT MARKERS: {result.no_connect_inserted}")
        for a in result.actions:
            if a.action == "insert_no_connect":
                print(f"  at ({a.x:.2f}, {a.y:.2f}): {a.description}")

    if result.wires_removed > 0:
        print(f"\n{'-' * 60}")
        print(f"DANGLING WIRES REMOVED: {result.wires_removed}")
        for a in result.actions:
            if a.action == "remove_wire":
                print(f"  at ({a.x:.2f}, {a.y:.2f}): {a.description}")

    if result.skipped_unknown > 0:
        print(f"\n{'-' * 60}")
        print(f"SKIPPED ({result.skipped_unknown} unknown type violations)")

    if result.skipped_duplicate > 0:
        print(f"SKIPPED ({result.skipped_duplicate} duplicate position violations)")

    if result.skipped_no_target > 0:
        print(f"\n{'-' * 60}")
        print(f"NO REPAIR TARGET ({result.skipped_no_target} violation(s))")
        print("  No position in the report, on another sheet, or no matching target at the")
        print("  reported position (for a PWR_FLAG, a power-input pin end); left untouched.")

    print(f"\n{'=' * 60}")

    remaining = result.total_violations - result.total_fixed
    if remaining <= 0:
        print("All targeted violations fixed!")
    else:
        print(f"{remaining} violation(s) remain unfixed")


if __name__ == "__main__":
    sys.exit(main())
