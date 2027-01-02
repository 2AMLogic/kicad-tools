"""
BOM export formats for different manufacturers.

Provides formatters to convert BOM data to manufacturer-specific formats.
"""

from __future__ import annotations

import csv
import io
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from kicad_tools.exceptions import ConfigurationError

if TYPE_CHECKING:
    from ..parts.cache import PartsCache
    from ..schema.bom import BOMItem

logger = logging.getLogger(__name__)


@dataclass
class BOMExportConfig:
    """Configuration for BOM export."""

    include_dnp: bool = False
    group_by_value: bool = True
    include_lcsc: bool = True
    include_mfr: bool = True


def _part_number(item: BOMItem, *fallbacks: str) -> str:
    """The manufacturer part number an export row prints for ``item``.

    ``BOMItem.mpn`` is the field the schematic, board and spec-overlay
    readers fill. ``mfr_part`` is the name this module read before issue
    #12110; it stays as a fallback for callers passing their own item
    objects, followed by any format-specific ``fallbacks``. A blank or
    whitespace-only field counts as missing, as it does in the readers.
    """
    for name in ("mpn", "mfr_part", *fallbacks):
        text = (getattr(item, name, "") or "").strip()
        if text:
            return text
    return ""


def _group_by(items: list[BOMItem], key: Callable[[BOMItem], tuple]) -> dict[tuple, list[BOMItem]]:
    """Collect ``items`` into rows, one per distinct ``key(item)``.

    A row prints a single value per column for all of its designators. Only
    a field that is part of ``key`` is the same for every member; any other
    column is taken from the row's first item.
    """
    groups: dict[tuple, list[BOMItem]] = {}
    for item in items:
        groups.setdefault(key(item), []).append(item)
    return groups


class BOMFormatter(ABC):
    """Abstract base class for BOM formatters."""

    # Manufacturer identifier
    manufacturer_id: str = ""
    manufacturer_name: str = ""

    def __init__(self, config: BOMExportConfig | None = None):
        self.config = config or BOMExportConfig()

    @abstractmethod
    def format(self, items: list[BOMItem]) -> str:
        """Format BOM items to manufacturer-specific format."""
        pass

    @abstractmethod
    def get_headers(self) -> list[str]:
        """Get column headers for this format."""
        pass

    def filter_items(self, items: list[BOMItem]) -> list[BOMItem]:
        """Filter items based on config.

        Always drops virtual items -- power symbols (``power:GND``,
        ``kicad_tools_pwr:VIN`` synthesized rails, any library symbol
        carrying KiCad's ``(power)`` flag, and any ``#`` reference such as
        ``#PWR``/``#FLG``; see #7615) and explicit "exclude from BOM" symbols (``in_bom=
        False``). These are schematic-only labels that don't represent
        a placed footprint, so they must not appear in the BOM CSV or
        the JLCPCB pre-flight will (correctly) flag a BOM/PCB mismatch.
        Issue #3291 surfaced this when the voltage-divider's synthesized
        ``VIN`` power symbol leaked into ``bom_jlcpcb.csv`` after the
        schematic was rewritten to use ``VIN`` instead of stock ``+5V``.
        """
        filtered = [item for item in items if not getattr(item, "is_virtual", False)]
        if self.config.include_dnp:
            return filtered
        return [item for item in filtered if not getattr(item, "dnp", False)]


class JLCPCBBOMFormatter(BOMFormatter):
    """BOM formatter for JLCPCB assembly service."""

    manufacturer_id = "jlcpcb"
    manufacturer_name = "JLCPCB"

    def get_headers(self) -> list[str]:
        """JLCPCB BOM column headers."""
        return ["Comment", "Designator", "Footprint", "LCSC Part #"]

    def format(self, items: list[BOMItem]) -> str:
        """
        Format BOM for JLCPCB.

        JLCPCB expects:
        - Comment: Component value
        - Designator: Reference designator(s), comma-separated for groups
        - Footprint: Footprint name
        - LCSC Part #: LCSC part number (e.g., C123456)

        Groups sharing an LCSC part number and footprint are merged into one
        line even when their Value text differs: JLCPCB flags BOM lines that
        match the same part and leaves every such line unticked, so the
        parts silently go unfitted (issue #9323). The merged line's Comment
        lists the distinct values joined with "; ". Items without an LCSC
        number are grouped by value and footprint as before.
        """
        filtered = self.filter_items(items)

        if self.config.group_by_value:
            grouped = self._group_items(filtered)
        else:
            # One row per item: the reference must be part of the key or
            # parts sharing (value, footprint, lcsc) collide and every
            # designator but the last is silently dropped (issue #9382).
            grouped = {
                (item.value, item.footprint, getattr(item, "lcsc", ""), item.reference): [item]
                for item in filtered
            }

        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(self.get_headers())

        rows = []
        for key, group_items in grouped.items():
            value, footprint, lcsc = key[:3]
            designators = ",".join(sorted(item.reference for item in group_items))
            if lcsc:
                # Merged across differing Value texts: list them all.
                # Empty/blank values are omitted so the Comment never gets a
                # leading "; " (issue #9380); an all-empty group stays "".
                value = "; ".join(
                    sorted({item.value for item in group_items if item.value.strip()})
                )
            rows.append((value, footprint, lcsc, designators))
        # Sort like the old (value, footprint, lcsc) key order, extended
        # deterministically to merged rows.
        rows.sort()
        for value, footprint, lcsc, designators in rows:
            writer.writerow([value, designators, footprint, lcsc])

        return output.getvalue()

    def _group_items(self, items: list[BOMItem]) -> dict[tuple, list[BOMItem]]:
        """Group items by footprint and LCSC part.

        Items sharing an LCSC part number and footprint are merged into one
        group even when their Value text differs: JLCPCB flags BOM lines
        matched to the same part and leaves every such line unticked
        (issue #9323). Items without an LCSC number are grouped by value
        and footprint, and never merged across values.
        """
        groups: dict[tuple, list[BOMItem]] = {}
        for item in items:
            lcsc = getattr(item, "lcsc", "")
            if lcsc:
                key = ("", item.footprint, lcsc)
            else:
                key = (item.value, item.footprint, "")
            if key not in groups:
                groups[key] = []
            groups[key].append(item)
        return groups


class PCBWayBOMFormatter(BOMFormatter):
    """BOM formatter for PCBWay assembly service."""

    manufacturer_id = "pcbway"
    manufacturer_name = "PCBWay"

    def get_headers(self) -> list[str]:
        """PCBWay BOM column headers."""
        return [
            "Item",
            "Designator",
            "Qty",
            "Manufacturer",
            "Mfr. Part #",
            "Description/Value",
            "Package/Footprint",
        ]

    def format(self, items: list[BOMItem]) -> str:
        """
        Format BOM for PCBWay.

        PCBWay expects:
        - Item: Row number
        - Designator: Reference designator(s)
        - Qty: Quantity
        - Manufacturer: Component manufacturer
        - Mfr. Part #: Manufacturer part number
        - Description/Value: Component value/description
        - Package/Footprint: Package size/footprint name

        Rows group parts sharing a value, footprint and manufacturer part
        number, so parts that differ only in part number keep their own
        row and their own "Mfr. Part #" (issue #12110).
        """
        filtered = self.filter_items(items)

        if self.config.group_by_value:
            grouped = _group_by(filtered, self._group_key)
        else:
            # One row per item: the reference must be part of the key or
            # parts sharing (value, footprint) collide and every designator
            # but the last is silently dropped (issue #9382).
            grouped = {(item.value, item.footprint, item.reference): [item] for item in filtered}

        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(self.get_headers())

        for idx, (key, group_items) in enumerate(sorted(grouped.items()), 1):
            value, footprint = key[:2]
            designators = ",".join(sorted(item.reference for item in group_items))
            qty = len(group_items)
            manufacturer = getattr(group_items[0], "manufacturer", "")
            mfr_part = _part_number(group_items[0])
            writer.writerow([idx, designators, qty, manufacturer, mfr_part, value, footprint])

        return output.getvalue()

    def _group_key(self, item: BOMItem) -> tuple:
        return (item.value, item.footprint, _part_number(item))


class SeeedBOMFormatter(BOMFormatter):
    """BOM formatter for Seeed Fusion assembly service."""

    manufacturer_id = "seeed"
    manufacturer_name = "Seeed Fusion"

    def get_headers(self) -> list[str]:
        """Seeed BOM column headers."""
        return ["Part/Designator", "Manufacturer Part Number/Seeed SKU", "Quantity"]

    def format(self, items: list[BOMItem]) -> str:
        """
        Format BOM for Seeed Fusion.

        Seeed expects:
        - Part/Designator: Reference designator(s)
        - Manufacturer Part Number/Seeed SKU: MPN or Seeed OPL SKU
        - Quantity: Number of components

        Rows group parts by the part number printed for them, whatever
        their value text. Parts with no part number fall back to one row
        per value, and never join a row that has one (issue #12110).
        """
        filtered = self.filter_items(items)

        if self.config.group_by_value:
            grouped = _group_by(filtered, self._group_key)
        else:
            grouped = {(item.reference,): [item] for item in filtered}

        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(self.get_headers())

        for _key, group_items in sorted(grouped.items()):
            designators = ",".join(sorted(item.reference for item in group_items))
            qty = len(group_items)
            writer.writerow([designators, self._identifier(group_items[0]), qty])

        return output.getvalue()

    @staticmethod
    def _identifier(item: BOMItem) -> str:
        """The MPN, or failing that the Seeed OPL SKU, printed for ``item``."""
        return _part_number(item, "seeed_sku")

    def _group_key(self, item: BOMItem) -> tuple:
        part = self._identifier(item)
        # The flag keeps a value standing in for a missing part number apart
        # from a real part number spelled the same way.
        return (part or item.value, bool(part))


class GenericBOMFormatter(BOMFormatter):
    """Generic BOM formatter with all available fields."""

    manufacturer_id = "generic"
    manufacturer_name = "Generic"

    def get_headers(self) -> list[str]:
        """Generic BOM column headers."""
        headers = ["Reference", "Value", "Footprint", "Quantity"]
        if self.config.include_lcsc:
            headers.append("LCSC")
        if self.config.include_mfr:
            headers.extend(["Manufacturer", "MPN"])
        return headers

    def format(self, items: list[BOMItem]) -> str:
        """Format BOM with all available fields.

        Rows group parts sharing a value and footprint -- and, when the MPN
        column is written (``include_mfr``), a manufacturer part number, so
        parts that differ only in part number keep their own row and their
        own MPN (issue #12110).
        """
        filtered = self.filter_items(items)

        if self.config.group_by_value:
            grouped = _group_by(filtered, self._group_key)
        else:
            grouped = {(item.reference,): [item] for item in filtered}

        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(self.get_headers())

        for _key, group_items in sorted(grouped.items()):
            refs = ",".join(sorted(item.reference for item in group_items))

            item = group_items[0]
            row = [refs, item.value, item.footprint, len(group_items)]

            if self.config.include_lcsc:
                row.append(getattr(item, "lcsc", ""))
            if self.config.include_mfr:
                row.extend(
                    [
                        getattr(item, "manufacturer", ""),
                        _part_number(item),
                    ]
                )

            writer.writerow(row)

        return output.getvalue()

    def _group_key(self, item: BOMItem) -> tuple:
        if self.config.include_mfr:
            return (item.value, item.footprint, _part_number(item))
        return (item.value, item.footprint)


# Registry of available formatters
BOM_FORMATTERS: dict[str, type[BOMFormatter]] = {
    "jlcpcb": JLCPCBBOMFormatter,
    "pcbway": PCBWayBOMFormatter,
    "seeed": SeeedBOMFormatter,
    "generic": GenericBOMFormatter,
}


def get_bom_formatter(manufacturer: str, config: BOMExportConfig | None = None) -> BOMFormatter:
    """
    Get BOM formatter for a manufacturer.

    Args:
        manufacturer: Manufacturer ID (jlcpcb, pcbway, seeed, generic)
        config: Export configuration

    Returns:
        BOMFormatter for the specified manufacturer

    Raises:
        ValueError: If manufacturer is not supported
    """
    formatter_class = BOM_FORMATTERS.get(manufacturer.lower())
    if formatter_class is None:
        available = list(BOM_FORMATTERS.keys())
        raise ConfigurationError(
            f"Unknown manufacturer: {manufacturer}",
            context={"manufacturer": manufacturer, "available": available},
            suggestions=[f"Use one of: {', '.join(available)}"],
        )
    return formatter_class(config)


def read_existing_lcsc_assignments(csv_path: Path) -> dict[tuple[str, str], str]:
    """Read LCSC part numbers from an existing JLCPCB BOM CSV.

    Parses the CSV and builds a lookup mapping ``(value, footprint)`` to
    the LCSC part number found in that row.  Column names are matched
    case-insensitively so the function works across minor format
    variations.

    Args:
        csv_path: Path to an existing BOM CSV file.

    Returns:
        A dict mapping ``(value, footprint)`` to the LCSC part number
        string.  Only rows with a non-empty LCSC value are included.
        Rows whose value joins distinct values with ``"; "`` (merged
        JLCPCB rows, issue #9323) additionally register each
        constituent value, so fresh per-value items still match.
    """
    assignments: dict[tuple[str, str], str] = {}
    try:
        with open(csv_path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                return assignments

            # Build a case-insensitive header map
            header_map: dict[str, str] = {h.lower().strip(): h for h in reader.fieldnames}

            # Identify the columns we need
            value_col = header_map.get("comment") or header_map.get("value")
            footprint_col = header_map.get("footprint") or header_map.get("package/footprint")
            lcsc_col = header_map.get("lcsc part #") or header_map.get("lcsc")

            if not (value_col and footprint_col and lcsc_col):
                return assignments

            for row in reader:
                value = (row.get(value_col) or "").strip()
                footprint = (row.get(footprint_col) or "").strip()
                lcsc = (row.get(lcsc_col) or "").strip()
                if value and footprint and lcsc:
                    assignments[(value, footprint)] = lcsc
                    # A merged JLCPCB row joins distinct values with
                    # "; " (issue #9323); register each constituent so
                    # the read-back merge still finds per-value items
                    # on regeneration.
                    if "; " in value:
                        for part in value.split("; "):
                            if part:
                                assignments[(part, footprint)] = lcsc
    except (OSError, UnicodeDecodeError, csv.Error):
        # If the file can't be read or parsed, return empty — the
        # caller will simply regenerate without merging.
        return {}
    return assignments


def apply_existing_lcsc_assignments(
    items: list[BOMItem],
    existing: dict[tuple[str, str], str],
    parts_cache: PartsCache | None = None,
) -> tuple[int, set[str]]:
    """Apply LCSC assignments from an existing BOM CSV to fresh items.

    Items that already have an LCSC number (schematic/spec priority) or
    are DNP are skipped. Chip resistors require catalogue evidence of their
    package even when the cache is unavailable. When ``parts_cache`` is provided, each
    candidate assignment is validated against the part's known
    parametric value and chip package; a clear mismatch is dropped with
    a WARNING instead of being propagated (issue #3590: one bad cache
    hit must not become sticky in the committed artifact via the
    read-back merge; issue #3597: same for right-value/wrong-package
    assignments like an 0402 part on 0805 footprints).

    Args:
        items: Fresh BOM items (modified in place).
        existing: Mapping of ``(value, footprint)`` to LCSC part number,
            as returned by :func:`read_existing_lcsc_assignments`.
        parts_cache: Optional local parts cache used to validate the
            read-back assignments.

    Returns:
        Tuple of (number of items that received an LCSC, set of
        references that were assigned).
    """
    return apply_lcsc_assignments(
        items, lambda i: existing.get((i.value, i.footprint)), parts_cache
    )


def apply_lcsc_assignments(
    items: list[BOMItem],
    previous_code: Callable[[BOMItem], str | None],
    parts_cache: PartsCache | None,
) -> tuple[int, set[str]]:
    """Validate and apply the previous order codes selected for individual references."""
    from .lcsc_value_check import (
        check_lcsc_against_cache,
        is_wire_landing,
        sourcing_problem,
    )

    merged_count = 0
    merged_refs: set[str] = set()

    for item in items:
        if getattr(item, "lcsc", "") or getattr(item, "dnp", False):
            continue
        if is_wire_landing(item.footprint):
            continue
        lcsc = previous_code(item)
        if not lcsc:
            continue

        mismatch = check_lcsc_against_cache(
            parts_cache, lcsc, item.value, item.reference, footprint=item.footprint
        )
        part = parts_cache.get(lcsc, ignore_expiry=True) if parts_cache else None
        problem = mismatch.describe() if mismatch else sourcing_problem(item, part)
        if problem:
            logger.warning(
                "Dropping LCSC assignment %s read back from existing BOM "
                "for %s %s [%s]: %s -- leaving row unassigned",
                lcsc,
                item.reference,
                item.value,
                item.footprint,
                problem,
            )
            continue

        item.lcsc = lcsc
        merged_refs.add(item.reference)
        merged_count += 1

    return merged_count, merged_refs


def export_bom(
    items: list[BOMItem],
    manufacturer: str = "generic",
    config: BOMExportConfig | None = None,
) -> str:
    """
    Export BOM to manufacturer-specific format.

    Args:
        items: List of BOM items
        manufacturer: Manufacturer ID
        config: Export configuration

    Returns:
        Formatted BOM as CSV string
    """
    formatter = get_bom_formatter(manufacturer, config)
    return formatter.format(items)
