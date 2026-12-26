"""
Manufacturing export command for kicad-tools CLI.

Usage:
    kct export board.kicad_pcb --mfr jlcpcb -o manufacturing/
    kct export board.kicad_pcb --mfr jlcpcb --dry-run
    kct export board.kicad_pcb --mfr jlcpcb --no-report
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from kicad_tools.cli.manufacturer_options import normalize_manufacturer_name
from kicad_tools.manufacturers import get_all_manufacturer_names

if TYPE_CHECKING:
    from kicad_tools.export.exposed_space_screen import Tolerance
    from kicad_tools.export.manufacturing import ManufacturingConfig
    from kicad_tools.export.pad_pair_gap import PadPair

# Single source for ``--stackup-id`` (Issue #6881): both this standalone parser
# and the unified ``kct export`` subparser in ``cli/parser.py`` read these, so
# the two can no longer drift. Each ID must be accepted by
# ``Stackup.jlcpcb_named`` (asserted in tests/test_export_cmd.py); kept as
# literals here because importing ``kicad_tools.physics`` would pull the whole
# physics package into CLI start-up.
STACKUP_ID_CHOICES: tuple[str, ...] = (
    "JLC04161H-3313",
    "JLC04161H-7628",
    "JLC041621-3313",
    "JLC041622-3313",
)
STACKUP_ID_HELP = (
    "Verify this factory construction against actual PCB layers and bundle ordering metadata"
)
USE_PROJECT_RULES_HELP = (
    "Use the sibling KiCad project's native rules. Verify the exported copper against the saved PCB. "
    "The target manufacturer still selects package formats and preflight checks. "
    "Use --no-silk-fix to preserve the authored silkscreen as well."
)
# Likewise shared with the unified ``kct export`` subparser (Issue #10492).
VERIFY_REVIEWED_COPPER_HELP = (
    "Publish only when every copper layer of the package's Gerbers equals a native plot of "
    "the saved board, taken before any rule was written or zone refilled (Issue #10492). "
    "Changed copper withholds the package, leaves the checked-out sources untouched and "
    "writes a diagnostic report beside the output directory; the manifest names the "
    "reviewed PCB by SHA-256. Cannot be combined with --no-gerbers"
)
# Likewise shared with the unified ``kct export`` subparser (Issues #10995, #11008).
EXPOSED_SPACE_SCREEN_HELP = (
    "Opt in to the exposed_space_screen preflight result (Issue #10995): every "
    "different-net gap on each exposed face of the shipped Gerber copper whose "
    "finished bound falls below its target. One tolerance model is given: a percentage "
    "conductor-space reduction (--exposed-space-reduction), bound = nominal_gap_mm * "
    "(1 - PCT/100), or an absolute edge allowance (--exposed-space-edge-allowance), "
    "never both. Each named net pair is judged against the larger of its two nets' "
    "net-class clearances from the board's .kicad_pro, and at least the explicit "
    "--exposed-space-target. The bound is a project routing target, not creepage, "
    "insulation certification or order acceptance: a layout target, not an insulation "
    "verdict. The supplier's submitted-artwork minimum and track-width tolerances are "
    "separate inputs. All four --exposed-space-* options are required together for the "
    "percentage model, and the three edge options for the absolute one; a standard export "
    "does not run it"
)
EXPOSED_SPACE_REDUCTION_HELP = (
    "The fabricator's conductor-space reduction in percent, strictly between 0 and 100 "
    "(Issue #10995); needs --exposed-space-target, --exposed-space-reduction-source and "
    "--exposed-space-target-source, and cannot be combined with --exposed-space-edge-allowance"
)
EXPOSED_SPACE_TARGET_HELP = (
    "The finished different-net gap the project asks for, in mm, positive and finite: a "
    "floor every pair is held to, which a net class with a larger clearance raises. "
    "Required with --exposed-space-reduction (Issue #10995); optional with "
    "--exposed-space-edge-allowance, which without it is judged against net classes alone"
)
EXPOSED_SPACE_REDUCTION_SOURCE_HELP = (
    "Where --exposed-space-reduction comes from: the supplier's document or URL (Issue #10995)"
)
EXPOSED_SPACE_TARGET_SOURCE_HELP = (
    "Where --exposed-space-target comes from, e.g. the project's routing class (Issue #10995)"
)
EXPOSED_SPACE_EDGE_ALLOWANCE_HELP = (
    "The fabricator's absolute etch allowance in mm, positive and finite (zero is refused): "
    "an outward movement of each opposing copper edge (Issue #11008). Needs "
    "--exposed-space-edge-interpretation and --exposed-space-edge-source, and cannot be "
    "combined with --exposed-space-reduction"
)
EXPOSED_SPACE_EDGE_INTERPRETATION_HELP = (
    "What --exposed-space-edge-allowance displaces, stated by you and never inferred from "
    "the supplier's label: per_edge moves each of the two opposing copper edges inward "
    "(bound = nominal_gap_mm - 2 * MM) or whole_gap comes off the gap as a whole "
    "(bound = nominal_gap_mm - MM). No default (Issue #11008)"
)
EXPOSED_SPACE_EDGE_SOURCE_HELP = (
    "Where --exposed-space-edge-allowance and its interpretation come from: the supplier's "
    "site matrix, document or URL, and how it labels the tolerance (Issue #11008)"
)
# Likewise shared with the unified ``kct export`` subparser (Issue #11280).
PAD_PAIR_HELP = (
    "Measure a named pair of physical lands on the shipped Gerber copper and add the "
    "pad_pair_gap preflight result to the JSON output and manifest, passing pairs included "
    "(Issue #11280). REF.PIN:REF.PIN selects each land by its X2 reference and pin, never by "
    "net, so two same-net pins of one connector are measured independently. The optional "
    ":MIN_MM (positive and finite) is the limit the pair is held to; without it the limit is "
    "the manufacturer profile's tht_smd_warning_mm, or 3.05 mm where the profile sets none. "
    "Each pair reports its edge-to-edge distance, closest points, limit with its source and "
    "signed margin; a land that is missing or matches more than one plotted object leaves "
    "that pair unmeasured. Repeatable. A malformed pair or limit is a usage error"
)
# Likewise shared with the unified ``kct export`` subparser (Issue #11453).
PLATED_HOLE_INSPECTION_HELP = (
    "Write plated_hole_inspection.csv for the first-article inspector (Issue #11453): one row "
    "per through-hole pair the project spec declares (bom_entries mounting_holes with a pitch, "
    "or lead_pitch), located on the shipped Gerber copper and Excellon drill files rather than "
    "the board file. Each row gives the board revision, designator, pad numbers, the submitted "
    "front-view XY coordinates in mm with the plated tool diameter and nominal pitch, the "
    "SHA-256 of the Gerber archive, drill file and copper layers it was read from, and blank "
    "actual_* fields for the inspector. A site the copper and drill files disagree on, or that "
    "cannot be uniquely matched (an unplated hole, a via, a shifted or missing flash), is "
    "status=review with its unresolved fields blank and a plated_hole_inspection WARN result; "
    "it never blocks the export. Cannot be combined with --no-gerbers"
)


PLATED_SLOT_INSPECTION_HELP = (
    "Write one row in plated_hole_inspection.csv per pad_leads slotted pad. "
    "The shipped Excellon tool path supplies the center, overall length, width and axis "
    "(degrees counterclockwise from front-view +X, modulo 180). The sheet records copper "
    "and drill hashes and leaves actual measurements blank. Combine with --plated-hole-inspection "
    "to include round pairs in the same sheet. Requires Gerbers."
)


SMT_ONLY_HELP = (
    "Quote factory assembly of surface-mount parts and write customer_fit.csv "
    "with the remaining fitted parts and their quantities per board"
)


# Keep the existing import available to callers of the standalone export module.
export_manufacturer_name = normalize_manufacturer_name


def _boards_arg(value: str) -> int:
    """argparse type for ``--boards``: an integer >= 1 (Issue #8121)."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError("--boards must be >= 1")
    return n


def _pad_pair_arg(value: str) -> PadPair:
    """argparse type for ``--pad-pair``: ``REF.PIN:REF.PIN[:MIN_MM]`` (Issue #11280).

    A malformed pair or a non-positive, non-finite limit is a usage error
    (exit 2) before any output exists, never a silent default.
    """
    from kicad_tools.export.pad_pair_gap import PadPair

    try:
        return PadPair.parse(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--pad-pair: {exc}") from None


def _find_pcb_for_export(directory: Path) -> Path | None:
    """Find a .kicad_pcb file in the given directory for export.

    Searches recursively and prefers routed files (*_routed.kicad_pcb)
    since those are the manufacturing-ready artifacts. Falls back to the
    primary (non-backup) PCB file if no routed version exists.

    Args:
        directory: Directory to search

    Returns:
        Path to PCB file if found, None otherwise
    """
    pcb_files = list(directory.glob("**/*.kicad_pcb"))
    # Filter out backup files
    pcb_files = [f for f in pcb_files if not f.name.endswith("-bak.kicad_pcb")]

    if not pcb_files:
        return None

    # Prefer routed files (manufacturing-ready)
    routed = [f for f in pcb_files if f.name.endswith("_routed.kicad_pcb")]
    if routed:
        return routed[0]

    # Fall back to non-routed PCB files
    return pcb_files[0]


def build_parser() -> argparse.ArgumentParser:
    """Build the standalone ``kct export`` argument parser.

    The unified ``kct`` parser (``cli/parser.py::_add_export_parser``) mirrors
    every option defined here; tests/test_export_cmd.py enforces that parity
    (Issue #6881).
    """
    parser = argparse.ArgumentParser(
        prog="kct export",
        description="Generate a complete manufacturing package.",
    )
    parser.add_argument(
        "pcb",
        help="Path to .kicad_pcb file or directory containing one",
    )
    parser.add_argument(
        "--stackup-id",
        choices=list(STACKUP_ID_CHOICES),
        help=STACKUP_ID_HELP,
    )
    parser.add_argument(
        "--mfr",
        "-m",
        default="jlcpcb",
        type=normalize_manufacturer_name,
        choices=[*get_all_manufacturer_names(), "generic"],
        help="Target manufacturer (default: jlcpcb)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output directory (default: <pcb-dir>/manufacturing/)",
    )
    parser.add_argument(
        "--sch",
        default=None,
        help="Path to .kicad_sch file (auto-detected by default)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be generated without writing files",
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="Skip report generation",
    )
    parser.add_argument(
        "--no-gerbers",
        action="store_true",
        help="Skip Gerber export",
    )
    parser.add_argument(
        "--no-bom",
        action="store_true",
        help="Skip BOM generation",
    )
    parser.add_argument(
        "--no-cpl",
        action="store_true",
        help="Skip CPL/pick-and-place generation",
    )
    parser.add_argument(
        "--no-project-zip",
        action="store_true",
        help="Skip KiCad project ZIP creation",
    )
    parser.add_argument("--use-project-rules", action="store_true", help=USE_PROJECT_RULES_HELP)
    parser.add_argument(
        "--no-ampacity-rules",
        action="store_true",
        help="Do not emit ampacity track_width floors into the sibling .kicad_dru",
    )
    parser.add_argument(
        "--no-silk-fix",
        dest="no_silk_fix",
        action="store_true",
        help=(
            "Skip the default silk legalisation pass (legalize_silk) that "
            "otherwise runs on the board before preflight and plotting judge "
            "silk (Issue #9799). With this flag authored silk is byte-identical."
        ),
    )
    parser.add_argument(
        "--no-project-models",
        dest="no_project_models",
        action="store_true",
        help=(
            "Ship no 3D bodies in kicad_project.zip (Issue #11919): the "
            "packaged board keeps every model ref as written and nothing "
            "under 3dmodels/ is written, whatever model library this host "
            "resolves. The default copies each resolvable body beside the "
            "board and rewrites its ref (Issue #7688)."
        ),
    )
    parser.add_argument(
        "--keep-versions",
        action="store_true",
        help="Preserve versioned vN/ report directories (default: flat report/ directory)",
    )
    parser.add_argument(
        "--keep-build-artifacts",
        action="store_true",
        help="Preserve intermediate report files (markdown, figures, data) in .build/ directory",
    )
    parser.add_argument(
        "--keep-gerber-files",
        action="store_true",
        help="Keep individual gerber/drill files alongside the zip archive",
    )
    parser.add_argument(
        "--auto-lcsc",
        action="store_true",
        default=True,
        help="Auto-match LCSC part numbers for JLCPCB BOMs (default: enabled)",
    )
    parser.add_argument(
        "--no-auto-lcsc",
        action="store_true",
        help="Disable LCSC auto-matching",
    )
    parser.add_argument(
        "--no-spec",
        action="store_true",
        help="Ignore the .kct spec for the BOM, purchasing list and assembly variant",
    )
    parser.add_argument(
        "--project-root",
        metavar="DIR",
        help="Root for project-relative export inputs (defaults to the PCB directory)",
    )
    parser.add_argument(
        "--spec",
        metavar="PATH",
        default=None,
        help=(
            "Use this .kct spec for BOM enrichment, the purchasing list and the assembly variant. "
            "The default searches upward from the PCB directory. "
            "--no-spec takes precedence. A missing PATH is an error."
        ),
    )
    parser.add_argument(
        "--no-merge-lcsc",
        action="store_true",
        help=(
            "Disable merging LCSC part numbers from an existing BOM CSV. By default the "
            "merge reads <output-dir>/bom_<mfr>.csv, so a new output directory has "
            "nothing to merge (see --merge-lcsc-from)"
        ),
    )
    parser.add_argument(
        "--merge-lcsc-from",
        metavar="BOM_CSV",
        default=None,
        help=(
            "Merge LCSC part numbers from this BOM CSV (e.g. the previous revision's "
            "verified bom_jlcpcb.csv) instead of <output-dir>/bom_<mfr>.csv. "
            "A missing file is an error; --no-merge-lcsc takes precedence"
        ),
    )
    parser.add_argument(
        "--skip-preflight",
        action="store_true",
        help=(
            "Skip BOM/ERC/LCSC/cosmetic pre-flight validation checks. Does NOT "
            "suppress the hard connectivity safety floor (net shorts / "
            "connectivity errors in a pre-existing DRC report still block "
            "export). Use --skip-drc-floor to override that too."
        ),
    )
    parser.add_argument(
        "--skip-drc-floor",
        action="store_true",
        help=(
            "Disable the connectivity safety floor that blocks export on net "
            "shorts or unconnected items found in a pre-existing DRC report. "
            "Only for known-safe "
            "workarounds -- shipping a shorted board is never safe."
        ),
    )
    parser.add_argument(
        "--strict-preflight",
        action="store_true",
        help="Block export when preflight checks fail (for CI; default: export proceeds with warnings)",
    )
    parser.add_argument(
        "--assembly-tier",
        default="auto",
        choices=["auto", "economic", "standard"],
        help=(
            "PCBA service tier preflight judges package/pitch limits against "
            "(Issue #7204): 'auto' (default) reports the cheapest tier the board "
            "fits; 'economic'/'standard' select a JLCPCB tier. Ignored by fabs "
            "with a single assembly service"
        ),
    )
    parser.add_argument(
        "--boards",
        type=_boards_arg,
        default=5,
        metavar="N",
        help=(
            "Boards in the assembly order (>= 1, default 5 = JLCPCB minimum); "
            "the stock preflight checks total fitted demand and the catalog minimum "
            "order for each LCSC part"
        ),
    )
    parser.add_argument(
        "--allow-unbuildable-bom",
        action="store_true",
        help=(
            "Allow export to proceed when the BOM contains refs with no PCB "
            "footprint (default: block, since the package would be unbuildable). "
            "Use only for partial/debug exports."
        ),
    )
    parser.add_argument(
        "--skip-drc",
        action="store_true",
        help="Skip DRC check in pre-flight validation",
    )
    parser.add_argument(
        "--skip-erc",
        action="store_true",
        help="Skip ERC check in pre-flight validation",
    )
    parser.add_argument(
        "--drc-report",
        default=None,
        help="Path to pre-existing DRC report file",
    )
    parser.add_argument(
        "--erc-report",
        default=None,
        help="Path to pre-existing ERC report file",
    )
    parser.add_argument(
        "--bom-source",
        default="schematic",
        choices=["schematic", "pcb", "auto"],
        help=(
            "Source for BOM data: 'schematic' (default) extracts from .kicad_sch; "
            "'pcb' extracts from PCB footprints (no schematic needed); "
            "'auto' uses schematic but falls back to PCB on reference mismatch"
        ),
    )
    parser.add_argument(
        "--vscore-layer",
        action="append",
        default=None,
        metavar="LAYER",
        help=(
            "Plot this user layer as a V-score layer (repeatable; Issue #6193). "
            "For panels whose partial or jump scores the outline geometry "
            "cannot prove; detected score layers are still added"
        ),
    )
    assembly_scope = parser.add_mutually_exclusive_group()
    assembly_scope.add_argument(
        "--smt-only",
        action="store_true",
        help=SMT_ONLY_HELP,
    )
    assembly_scope.add_argument(
        "--include-tht",
        action="store_true",
        help="Include through-hole components in CPL (only needed for fabs whose CPL excludes them by default; JLCPCB includes them)",
    )
    parser.add_argument(
        "--via-land-overlap",
        action="store_true",
        help=(
            "Measure the shipped PCBA archive for plated drills that overlap the solder-mask "
            "opening, stencil opening and an SMD land on the same face, routed vias and the "
            "footprints' own holes alike; adds the via_land_overlap and "
            "footprint_hole_land_overlap preflight results to the JSON output and manifest "
            "(Issues #10357, #11271)"
        ),
    )
    parser.add_argument(
        "--verify-reviewed-copper",
        dest="verify_reviewed_copper",
        action="store_true",
        help=VERIFY_REVIEWED_COPPER_HELP,
    )
    parser.add_argument(
        "--exposed-space-reduction",
        dest="exposed_space_reduction_pct",
        type=float,
        default=None,
        metavar="PCT",
        help=EXPOSED_SPACE_SCREEN_HELP + ". " + EXPOSED_SPACE_REDUCTION_HELP,
    )
    parser.add_argument(
        "--exposed-space-target",
        dest="exposed_space_target_mm",
        type=float,
        default=None,
        metavar="MM",
        help=EXPOSED_SPACE_TARGET_HELP,
    )
    parser.add_argument(
        "--exposed-space-reduction-source",
        dest="exposed_space_reduction_source",
        default=None,
        metavar="TEXT",
        help=EXPOSED_SPACE_REDUCTION_SOURCE_HELP,
    )
    parser.add_argument(
        "--exposed-space-target-source",
        dest="exposed_space_target_source",
        default=None,
        metavar="TEXT",
        help=EXPOSED_SPACE_TARGET_SOURCE_HELP,
    )
    parser.add_argument(
        "--exposed-space-edge-allowance",
        dest="exposed_space_edge_allowance_mm",
        type=float,
        default=None,
        metavar="MM",
        help=EXPOSED_SPACE_EDGE_ALLOWANCE_HELP,
    )
    parser.add_argument(
        "--exposed-space-edge-interpretation",
        dest="exposed_space_edge_interpretation",
        default=None,
        metavar="per_edge|whole_gap",
        help=EXPOSED_SPACE_EDGE_INTERPRETATION_HELP,
    )
    parser.add_argument(
        "--exposed-space-edge-source",
        dest="exposed_space_edge_source",
        default=None,
        metavar="TEXT",
        help=EXPOSED_SPACE_EDGE_SOURCE_HELP,
    )
    parser.add_argument(
        "--pad-pair",
        dest="pad_pair",
        action="append",
        type=_pad_pair_arg,
        default=None,
        metavar="REF.PIN:REF.PIN[:MIN_MM]",
        help=PAD_PAIR_HELP,
    )
    parser.add_argument(
        "--plated-hole-inspection",
        dest="plated_hole_inspection",
        action="store_true",
        help=PLATED_HOLE_INSPECTION_HELP,
    )
    parser.add_argument(
        "--plated-slot-inspection",
        dest="plated_slot_inspection",
        action="store_true",
        help=PLATED_SLOT_INSPECTION_HELP,
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=["text", "json"],
        help="Output format (default: text)",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the kct export command."""
    args = build_parser().parse_args(argv)
    return run_export(args)


def build_manufacturing_config(
    *,
    output_dir: Path,
    stackup_id: str | None = None,
    include_bom: bool = True,
    include_pnp: bool = True,
    include_gerbers: bool = True,
    include_report: bool = True,
    include_project_zip: bool = True,
    emit_ampacity_rules: bool = True,
    emit_drc_constraints: bool = True,
    auto_lcsc: bool = True,
    no_spec: bool = False,
    spec_path: Path | None = None,
    project_root: Path | None = None,
    merge_lcsc: bool = True,
    merge_lcsc_from: Path | None = None,
    bom_source: str = "schematic",
    skip_preflight: bool = False,
    skip_drc: bool = False,
    skip_erc: bool = False,
    skip_drc_floor: bool = False,
    drc_report_path: str | None = None,
    erc_report_path: str | None = None,
    assembly_tier: str = "auto",
    boards: int = 5,
    strict_preflight: bool = False,
    allow_unbuildable_bom: bool = False,
    include_tht: bool = False,
    smt_only: bool = False,
    keep_gerber_files: bool = False,
    vscore_layers: list[str] | None = None,
    keep_versions: bool = False,
    keep_build_artifacts: bool = False,
    silk_fix: bool = True,
    via_land_overlap: bool = False,
    verify_reviewed_copper: bool = False,
    exposed_space: Tolerance | None = None,
    pad_pairs: tuple[PadPair, ...] = (),
    plated_hole_inspection: bool = False,
    plated_slot_inspection: bool = False,
    bundle_project_models: bool = True,
) -> ManufacturingConfig:
    """Build the ``PreflightConfig`` + ``ManufacturingConfig`` ``kct export`` uses.

    Used by :func:`run_export` (Issue #7260) to run the preflight,
    strict-mode, unbuildable-BOM and DRC-safety-floor gates.  Every default matches the ``kct export`` flag
    default.
    """
    from kicad_tools.export.manufacturing import ManufacturingConfig
    from kicad_tools.export.preflight import PreflightConfig

    preflight_cfg = PreflightConfig(
        skip_all=skip_preflight,
        skip_drc=skip_drc,
        skip_erc=skip_erc,
        skip_drc_floor=skip_drc_floor,
        drc_report_path=drc_report_path,
        erc_report_path=erc_report_path,
        assembly_tier=assembly_tier or "auto",
        order_boards=boards,
    )

    # Build PnP configuration when --include-tht is specified
    pnp_config = None
    if include_tht:
        from kicad_tools.export.pnp import PnPExportConfig

        pnp_config = PnPExportConfig(exclude_tht=False)

    # Build Gerber configuration when --keep-gerber-files is specified
    gerber_config = None
    vscore = list(vscore_layers or [])
    if keep_gerber_files or vscore:
        from kicad_tools.export.gerber import GerberConfig

        gerber_config = GerberConfig(
            clean_after_zip=not keep_gerber_files,
            vscore_layers=vscore,
        )

    return ManufacturingConfig(
        stackup_id=stackup_id,
        output_dir=output_dir,
        include_bom=include_bom,
        include_pnp=include_pnp,
        include_gerbers=include_gerbers,
        include_report=include_report,
        include_project_zip=include_project_zip,
        emit_ampacity_rules=emit_ampacity_rules,
        emit_drc_constraints=emit_drc_constraints,
        auto_lcsc=auto_lcsc,
        no_spec=no_spec,
        spec_path=spec_path,
        project_root=project_root,
        merge_lcsc=merge_lcsc,
        merge_lcsc_from=merge_lcsc_from,
        bom_source=bom_source,
        preflight=preflight_cfg,
        strict_preflight=strict_preflight,
        block_on_unbuildable_bom=not allow_unbuildable_bom,
        pnp_config=pnp_config,
        smt_only=smt_only,
        gerber_config=gerber_config,
        latest_report_only=not keep_versions,
        keep_build_artifacts=keep_build_artifacts,
        silk_fix=silk_fix,
        via_land_overlap=via_land_overlap,
        verify_reviewed_copper=verify_reviewed_copper,
        exposed_space=exposed_space,
        pad_pairs=pad_pairs,
        plated_hole_inspection=plated_hole_inspection,
        plated_slot_inspection=plated_slot_inspection,
        bundle_project_models=bundle_project_models,
    )


def run_export(args: argparse.Namespace) -> int:
    """Execute the export command with parsed arguments."""
    import json

    from kicad_tools.export.manufacturing import ManufacturingPackage

    input_path = Path(args.pcb).resolve()

    if not input_path.exists():
        print(f"Error: Path not found: {input_path}", file=sys.stderr)
        return 1

    if input_path.is_dir():
        # Auto-discover PCB file in directory (consistent with kct build/check)
        pcb_path = _find_pcb_for_export(input_path)
        if pcb_path is None:
            print(
                f"Error: No .kicad_pcb file found in directory: {input_path}",
                file=sys.stderr,
            )
            print(
                "Hint: Specify a .kicad_pcb file directly, or ensure the directory contains one.",
                file=sys.stderr,
            )
            return 1
    elif input_path.suffix != ".kicad_pcb":
        print(f"Error: Expected .kicad_pcb file, got: {input_path.name}", file=sys.stderr)
        print("Hint: Provide a .kicad_pcb file or a directory containing one.", file=sys.stderr)
        return 1
    else:
        pcb_path = input_path

    root_arg = getattr(args, "project_root", None)
    project_root = Path(root_arg).resolve() if root_arg else None
    if project_root is not None and (
        not project_root.is_dir() or not pcb_path.resolve().is_relative_to(project_root)
    ):
        print(f"Error: --project-root must be a directory containing {pcb_path}", file=sys.stderr)
        return 1

    spec_arg = getattr(args, "spec", None)
    spec_path = Path(spec_arg) if spec_arg else None
    if spec_path is not None and not spec_path.is_file():
        print(f"Error: Spec file not found: {spec_path}", file=sys.stderr)
        return 1

    merge_from_arg = getattr(args, "merge_lcsc_from", None)
    merge_lcsc_from = Path(merge_from_arg) if merge_from_arg else None
    if (
        merge_lcsc_from is not None
        and not getattr(args, "no_merge_lcsc", False)
        and not merge_lcsc_from.is_file()
    ):
        print(f"Error: --merge-lcsc-from file not found: {merge_lcsc_from}", file=sys.stderr)
        return 1

    # Issue #10492: refused here, before any output directory exists.  The
    # library refuses the same combination for callers that build the config
    # themselves.
    verify_reviewed_copper = getattr(args, "verify_reviewed_copper", False)
    use_project_rules = getattr(args, "use_project_rules", False)
    if use_project_rules and not pcb_path.with_suffix(".kicad_pro").is_file():
        print(
            f"Error: --use-project-rules needs {pcb_path.with_suffix('.kicad_pro')}",
            file=sys.stderr,
        )
        return 1
    if use_project_rules and not args.no_gerbers:
        verify_reviewed_copper = True
    if verify_reviewed_copper and args.no_gerbers:
        print(
            "Error: --verify-reviewed-copper compares the package's Gerber copper with the "
            "saved board, so it cannot be combined with --no-gerbers.",
            file=sys.stderr,
        )
        return 1
    # Issue #11453: the sheet locates its sites on the package's Gerber and
    # drill files, so refused here, before any output directory exists.
    slot_inspection = getattr(args, "plated_slot_inspection", False)
    hole_inspection = getattr(args, "plated_hole_inspection", False)
    if args.no_gerbers and (hole_inspection or slot_inspection):
        option = "--plated-slot-inspection" if slot_inspection else "--plated-hole-inspection"
        print(
            f"Error: {option} locates each hole on the package's Gerber and "
            "drill files, so it cannot be combined with --no-gerbers.",
            file=sys.stderr,
        )
        return 1

    # Issues #10995 / #11008: refused here, before any output directory exists.
    # The screen has no defaults, so a partial, mixed or invalid specification
    # is an error rather than a measurement that silently ran on a guess.
    from kicad_tools.export.exposed_space_screen import EdgeAllowance, opt_in_spec

    try:
        exposed_space = opt_in_spec(
            getattr(args, "exposed_space_reduction_pct", None),
            getattr(args, "exposed_space_target_mm", None),
            getattr(args, "exposed_space_reduction_source", None),
            getattr(args, "exposed_space_target_source", None),
            getattr(args, "exposed_space_edge_allowance_mm", None),
            getattr(args, "exposed_space_edge_interpretation", None),
            getattr(args, "exposed_space_edge_source", None),
        )
    except ValueError as exc:
        print(f"Error: --exposed-space-*: {exc}", file=sys.stderr)
        return 1
    if (
        isinstance(exposed_space, EdgeAllowance)
        and exposed_space.target_mm is None
        and not pcb_path.with_suffix(".kicad_pro").is_file()
    ):
        # Without an explicit floor the pairs are judged against net classes, so
        # there must be a project to read them from.
        print(
            f"Error: --exposed-space-*: an edge allowance with no --exposed-space-target is "
            f"judged against net classes, so it needs {pcb_path.with_suffix('.kicad_pro')} "
            "(or --exposed-space-target and --exposed-space-target-source)",
            file=sys.stderr,
        )
        return 1

    # Determine output directory
    output_dir = Path(args.output) if args.output else pcb_path.parent / "manufacturing"

    config = build_manufacturing_config(
        output_dir=output_dir,
        stackup_id=getattr(args, "stackup_id", None),
        include_bom=not args.no_bom,
        include_pnp=not args.no_cpl,
        include_gerbers=not args.no_gerbers,
        include_report=not args.no_report,
        include_project_zip=not args.no_project_zip,
        emit_ampacity_rules=not getattr(args, "no_ampacity_rules", False),
        emit_drc_constraints=not use_project_rules,
        auto_lcsc=args.auto_lcsc and not args.no_auto_lcsc,
        no_spec=getattr(args, "no_spec", False),
        spec_path=spec_path,
        project_root=project_root,
        merge_lcsc=not getattr(args, "no_merge_lcsc", False),
        merge_lcsc_from=merge_lcsc_from,
        bom_source=getattr(args, "bom_source", "schematic"),
        skip_preflight=getattr(args, "skip_preflight", False),
        skip_drc=getattr(args, "skip_drc", False),
        skip_erc=getattr(args, "skip_erc", False),
        skip_drc_floor=getattr(args, "skip_drc_floor", False),
        drc_report_path=getattr(args, "drc_report", None),
        erc_report_path=getattr(args, "erc_report", None),
        assembly_tier=getattr(args, "assembly_tier", "auto") or "auto",
        boards=getattr(args, "boards", 5),
        strict_preflight=getattr(args, "strict_preflight", False),
        allow_unbuildable_bom=getattr(args, "allow_unbuildable_bom", False),
        smt_only=getattr(args, "smt_only", False),
        include_tht=getattr(args, "include_tht", False),
        keep_gerber_files=getattr(args, "keep_gerber_files", False),
        vscore_layers=list(getattr(args, "vscore_layer", None) or []),
        keep_versions=getattr(args, "keep_versions", False),
        keep_build_artifacts=getattr(args, "keep_build_artifacts", False),
        silk_fix=not getattr(args, "no_silk_fix", False),
        via_land_overlap=getattr(args, "via_land_overlap", False),
        verify_reviewed_copper=verify_reviewed_copper,
        exposed_space=exposed_space,
        pad_pairs=tuple(getattr(args, "pad_pair", None) or ()),
        plated_hole_inspection=hole_inspection,
        plated_slot_inspection=slot_inspection,
        bundle_project_models=not getattr(args, "no_project_models", False),
    )

    pkg = ManufacturingPackage(
        pcb_path=pcb_path,
        schematic_path=args.sch,
        manufacturer=args.mfr,
        config=config,
    )

    output_format = getattr(args, "output_format", "text")

    # Dry run
    if args.dry_run:
        result = pkg.export(output_dir, dry_run=True)
        if output_format == "json":
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "files": [f.name for f in result.all_files],
                        "errors": result.errors,
                    }
                )
            )
        else:
            print("Dry run -- the following files would be generated:")
            print(f"  Output directory: {result.output_dir}")
            for f in result.all_files:
                print(f"  - {f.name}")
            if verify_reviewed_copper:
                # Issue #10492: nothing is prepared or plotted on a dry run.
                print("  (The reviewed-copper comparison runs on a real export, not on a dry run.)")
        # A refusal the real run would raise (Issue #10431: an invalid
        # purchasing row) must not hide behind a dry run's file listing.
        if result.errors:
            print(f"\n{len(result.errors)} error(s) during dry run:", file=sys.stderr)
            for err in result.errors:
                print(f"  - {err}", file=sys.stderr)
        return 0 if result.success else 1

    # Normal run with progress output
    quiet = getattr(args, "global_quiet", False)

    if not quiet and output_format == "text":
        print(f"Generating manufacturing package for {args.mfr}...")
        print(f"  PCB: {pcb_path}")
        print(f"  Output: {output_dir}")
        print()

    result = pkg.export(output_dir)

    # Display preflight results
    if result.preflight_results and output_format == "text" and not quiet:
        from kicad_tools.export.preflight import smd_edge_budget_report_lines

        print("Pre-flight checks:")
        for pr in result.preflight_results:
            status_tag = f"[{pr.status}]"
            print(f"  {status_tag:6s} {pr.name}: {pr.message}")
            if pr.details and pr.status != "OK":
                print(f"         {pr.details}")
            # Issue #11274: the derived edge budget matters most on a board
            # that passes, where ``details`` is not printed.
            for line in smd_edge_budget_report_lines(pr.data, sites=pr.status == "OK"):
                print(f"         {line}")
        print()

    # Display preflight warnings (non-blocking failures) in text mode
    if result.warnings and output_format == "text" and not quiet:
        print(f"Preflight warnings ({len(result.warnings)}):")
        for warn in result.warnings:
            print(f"  - {warn}")
        print()

    # Issue #9799: name the default silk pass's result and unresolved items.
    if result.silk_fix and output_format == "text" and not quiet:
        from .silk_default_pass import print_silk_pass_result

        print_silk_pass_result(result.silk_fix)
        print()

    # JSON output mode
    if output_format == "json":
        json_result: dict = {
            "success": result.success,
            "output_dir": str(result.output_dir),
            "files": [str(f) for f in result.all_files],
            "errors": result.errors,
        }
        if result.warnings:
            json_result["warnings"] = result.warnings
        if result.preflight_results:
            json_result["preflight"] = [pr.to_dict() for pr in result.preflight_results]
        if result.silk_fix is not None:
            # Issue #9799: the default silk legalisation pass outcome.
            json_result["silk_fix"] = result.silk_fix
        if result.reviewed_copper is not None:
            # Issue #10492: the reviewed-copper comparison, published or withheld.
            json_result["reviewed_copper"] = result.reviewed_copper
        print(json.dumps(json_result, indent=2))
        return 0 if result.success else 1

    if not quiet:
        if result.assembly_result:
            if result.assembly_result.bom_path:
                print(f"  [ok] BOM: {result.assembly_result.bom_path.name}")
            if result.assembly_result.customer_fit_path:
                print(f"  [ok] Customer-fit parts: {result.assembly_result.customer_fit_path.name}")
            if result.assembly_result.pnp_path:
                print(f"  [ok] CPL: {result.assembly_result.pnp_path.name}")
                for line in result.assembly_result.rotation_review_lines():
                    print(f"  {line}")
            if result.assembly_result.gerber_path:
                gerber_rel = result.bundle_relpath(result.assembly_result.gerber_path)
                print(f"  [ok] Gerbers: {gerber_rel}")
            # Report spec overlay results
            if result.assembly_result.spec_overlay:
                overlay = result.assembly_result.spec_overlay
                print()
                for line in overlay.summary_lines():
                    print(f"  {line}")
            if result.assembly_result.lcsc_merge_source:
                print(f"  {result.assembly_result.lcsc_merge_source}")
            for conflict in result.assembly_result.lcsc_merge_conflicts:
                print(f"  [warn] LCSC merge source disagrees with assigned LCSC: {conflict}")
            for skipped in result.assembly_result.lcsc_merge_exempt_skipped:
                print(f"  LCSC merge skipped spec-exempt part: {skipped}")
            # Report LCSC enrichment results
            if result.assembly_result.lcsc_enrichment:
                enrichment = result.assembly_result.lcsc_enrichment
                print()
                for line in enrichment.summary_lines():
                    print(f"  {line}")
        # Issue #10431: the supplementary purchasing list, and what is still
        # undecided in it, so an unresolved selection is never only in a file.
        if result.purchasing_path:
            print(f"  [ok] Purchasing list: {result.bundle_relpath(result.purchasing_path)}")
            if result.purchasing_pending:
                print(f"  {len(result.purchasing_pending)} purchasing selection(s) still pending:")
                for description in result.purchasing_pending:
                    print(f"    - {description}")
        # Issue #11188: the harness wire list between purchased parts.
        if result.harness_path:
            print(f"  [ok] Harness wire list: {result.bundle_relpath(result.harness_path)}")
            print(f"  {result.harness_wires} wire(s) to assemble by hand")
        # Issue #11453: the inspection sheet, and where its sites need review.
        if result.plated_hole_inspection_path:
            print(
                f"  [ok] Plated-hole inspection: "
                f"{result.bundle_relpath(result.plated_hole_inspection_path)}"
            )
        if result.report_path:
            print(f"  [ok] Report: {result.report_path.name}")
        if result.project_zip_path:
            print(f"  [ok] Project ZIP: {result.project_zip_path.name}")
        if result.manifest_path:
            print(f"  [ok] Manifest: {result.manifest_path.name}")
        # Issue #10492: name the board whose saved copper the package was verified against.
        reviewed_copper = result.reviewed_copper
        if reviewed_copper is not None and reviewed_copper["status"] == "identical":
            reviewed_pcb = reviewed_copper["reviewed_pcb"]
            print(
                f"  [ok] Reviewed copper: all {len(reviewed_copper['layers'])} layer(s) equal "
                f"the saved {reviewed_pcb['name']} (sha256 {reviewed_pcb['sha256']}); the "
                "checked-out sources were not modified"
            )

    if result.errors:
        print(f"\n{len(result.errors)} error(s) during export:", file=sys.stderr)
        for err in result.errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if not quiet:
        n_files = len(result.all_files)
        print(f"\nDone -- {n_files} file(s) written to {output_dir}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
