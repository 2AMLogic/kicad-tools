"""High-voltage isolation options ``kct audit`` and ``kct readiness`` share.

Each command parses these options twice.  The unified ``kct`` subparser in
:mod:`kicad_tools.cli.parser` accepts them, the command rebuilds an argument
list from what it parsed, and the standalone parser in
:mod:`kicad_tools.cli.audit_cmd` / :mod:`kicad_tools.cli.readiness_cmd`
validates that list again.  A flag, choice or default changed on one side
only makes a documented command fail at one of the two steps (Issue #5979 was
a flag missing from the unified side), so every flag name, type, default and
choice list is declared once, here (Issue #12065).

What differs between the four parsers is passed in by the caller:

* ``dest_prefix`` -- the unified parsers store ``audit_hv_*`` /
  ``readiness_hv_*``, like the rest of each subcommand's arguments; the
  standalone parsers store plain ``hv_*``.
* ``placeholders`` -- the unified ``kct readiness`` usage names its values
  ``NAME`` / ``MM`` / ``V``.
* the help wording of ``--hv-net-class``, ``--hv-min`` and ``--hv-standard``,
  which is not the same on all four ``--help`` screens.  The defaults are the
  standalone ``audit_cmd`` wording; a wording two other parsers share is a
  constant below, and one only a single parser uses stays at its call site.

Import-light on purpose: ``create_parser()`` runs on every ``kct`` invocation
(Issue #11823), so this module imports nothing beyond :mod:`argparse`.
"""

from __future__ import annotations

import argparse

__all__ = [
    "READINESS_HV_NET_CLASS_HELP",
    "UNIFIED_HV_STANDARD_HELP",
    "add_hv_audit_arguments",
    "add_hv_isolation_arguments",
]

_NET_CLASS_HELP = "Net class treated as the HV group for the isolation audit (default: HV)"
#: ``--hv-net-class`` as both ``kct readiness`` parsers word it.
READINESS_HV_NET_CLASS_HELP = "Net-class name identifying high-voltage nets (default: HV)"
_MIN_HELP = (
    "Manual required creepage (surface-path) distance in mm (phase-1). "
    "When combined with --hv-standard the stricter creepage bound governs."
)
_STANDARD_HELP = (
    "Derive the required creepage AND clearance from an IEC standard "
    "table (iec60664 / iec62368) instead of --hv-min. Requires "
    "--hv-working-voltage and --hv-pollution-degree. Engineering aid, "
    "NOT a certification."
)
#: ``--hv-standard`` as both unified ``kct`` subparsers word it.
UNIFIED_HV_STANDARD_HELP = (
    "Derive the required creepage AND clearance from an IEC standard "
    "table instead of --hv-min. Requires --hv-working-voltage and "
    "--hv-pollution-degree. Engineering aid, NOT a certification."
)


def add_hv_isolation_arguments(
    parser: argparse.ArgumentParser,
    *,
    dest_prefix: str = "",
    placeholders: bool = False,
    net_class_help: str = _NET_CLASS_HELP,
    min_help: str = _MIN_HELP,
    standard_help: str = _STANDARD_HELP,
) -> None:
    """Register the six HV options ``kct audit`` and ``kct readiness`` both accept.

    Each value lands on ``<dest_prefix>hv_<name>``.  ``placeholders`` names the
    free-form values ``NAME`` / ``MM`` / ``V`` in the usage instead of
    argparse's upper-cased ``dest``.
    """
    parser.add_argument(
        "--hv-net-class",
        dest=f"{dest_prefix}hv_net_class",
        metavar="NAME" if placeholders else None,
        default="HV",
        help=net_class_help,
    )
    parser.add_argument(
        "--hv-min",
        dest=f"{dest_prefix}hv_min",
        metavar="MM" if placeholders else None,
        type=float,
        default=None,
        help=min_help,
    )
    parser.add_argument(
        "--hv-standard",
        dest=f"{dest_prefix}hv_standard",
        choices=["iec60664", "iec62368"],
        default=None,
        help=standard_help,
    )
    parser.add_argument(
        "--hv-working-voltage",
        dest=f"{dest_prefix}hv_working_voltage",
        metavar="V" if placeholders else None,
        type=float,
        default=None,
        help="RMS working voltage in volts (required with --hv-standard).",
    )
    parser.add_argument(
        "--hv-pollution-degree",
        dest=f"{dest_prefix}hv_pollution_degree",
        type=int,
        choices=[1, 2, 3],
        default=None,
        help="IEC pollution degree 1/2/3 (required with --hv-standard).",
    )
    parser.add_argument(
        "--hv-material-group",
        dest=f"{dest_prefix}hv_material_group",
        choices=["I", "II", "IIIa", "IIIb"],
        default="IIIa",
        help="Insulation material group by CTI (default: IIIa, conservative for FR-4).",
    )


def add_hv_audit_arguments(parser: argparse.ArgumentParser, *, dest_prefix: str = "") -> None:
    """Register the two HV options only ``kct audit`` accepts.

    ``kct readiness`` has no ``--hv-overvoltage-category`` / ``--hv-insulation``:
    its HV gate calls the isolation check without them, so that check's own
    defaults apply.
    """
    parser.add_argument(
        "--hv-overvoltage-category",
        dest=f"{dest_prefix}hv_overvoltage_category",
        choices=["I", "II", "III", "IV"],
        default="II",
        help=(
            "IEC 60664-1 overvoltage category for the derived clearance "
            "(Table F.1 rated impulse voltage).  Default II (mains appliance)."
        ),
    )
    parser.add_argument(
        "--hv-insulation",
        dest=f"{dest_prefix}hv_insulation",
        choices=["basic", "supplementary", "reinforced"],
        default="basic",
        help=(
            "Insulation type the derived creepage/clearance must provide "
            "(IEC 60664-1 clause 5.2.5 / 6.2).  Default basic; opt in to "
            "reinforced for mains-to-SELV barriers (Table F.1 impulse voltage "
            "one step higher, 2x creepage).  supplementary uses the basic values."
        ),
    )
