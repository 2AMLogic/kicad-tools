"""ERC report parsing for KiCad JSON and text formats."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .violation import ERCViolation, ERCViolationType, Severity

if TYPE_CHECKING:
    from kicad_tools.validate.filters import ViolationFilter

_KICAD_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_ITEM_POS_IN_MM_FROM = (10, 0, 7)
_MM_PER_HUNDREDTH = 100.0
_POSITION_DECIMALS = 6


@dataclass
class ERCReport:
    """Parsed ERC report from KiCad."""

    source_file: str = ""
    kicad_version: str = ""
    coordinate_units: str = "mm"
    violations: list[ERCViolation] = field(default_factory=list)
    #: sha256 of the checked schematic's raw bytes, from the report's
    #: top-level ``schematic_sha256`` key (issue #7190).  ``kct build``'s ERC
    #: step stamps it into kicad-cli's JSON; ``None`` when absent.
    schematic_sha256: str | None = None

    @property
    def violation_count(self) -> int:
        """Total number of violations (excluding excluded ones)."""
        return sum(1 for v in self.violations if not v.excluded)

    @property
    def error_count(self) -> int:
        """Number of error-level violations."""
        return sum(1 for v in self.violations if v.is_error and not v.excluded)

    @property
    def warning_count(self) -> int:
        """Number of warning-level violations."""
        return sum(1 for v in self.violations if v.severity == Severity.WARNING and not v.excluded)

    @property
    def exclusion_count(self) -> int:
        """Number of excluded violations."""
        return sum(1 for v in self.violations if v.excluded)

    @property
    def errors(self) -> list[ERCViolation]:
        """Get only error-level violations."""
        return [v for v in self.violations if v.is_error and not v.excluded]

    @property
    def warnings(self) -> list[ERCViolation]:
        """Get only warning-level violations."""
        return [v for v in self.violations if v.severity == Severity.WARNING and not v.excluded]

    @property
    def exclusions(self) -> list[ERCViolation]:
        """Get excluded violations."""
        return [v for v in self.violations if v.excluded]

    def apply_filters(
        self,
        filters: "list[ViolationFilter]",
    ) -> "ERCReport":
        """Return a new report with violations filtered/reclassified.

        Args:
            filters: List of :class:`ViolationFilter` rules to apply.

        Returns:
            A new :class:`ERCReport` containing only the kept violations
            (those not suppressed by ``action="ignore"`` rules).
        """
        from kicad_tools.validate.filters import FilterEngine

        engine = FilterEngine(filters)
        result = engine.apply(self.violations)
        return ERCReport(
            source_file=self.source_file,
            kicad_version=self.kicad_version,
            coordinate_units=self.coordinate_units,
            violations=result.kept,
            schematic_sha256=self.schematic_sha256,
        )

    def by_type(self, vtype: ERCViolationType) -> list[ERCViolation]:
        """Get violations of a specific type."""
        return [v for v in self.violations if v.type == vtype and not v.excluded]

    def by_sheet(self, sheet: str) -> list[ERCViolation]:
        """Get violations in a specific sheet."""
        return [v for v in self.violations if v.sheet == sheet and not v.excluded]

    def violations_by_type(self) -> dict[ERCViolationType, list[ERCViolation]]:
        """Group violations by type."""
        result: dict[ERCViolationType, list[ERCViolation]] = {}
        for v in self.violations:
            if v.excluded:
                continue
            if v.type not in result:
                result[v.type] = []
            result[v.type].append(v)
        return result

    def violations_by_sheet(self) -> dict[str, list[ERCViolation]]:
        """Group violations by sheet."""
        result: dict[str, list[ERCViolation]] = defaultdict(list)
        for v in self.violations:
            if not v.excluded:
                sheet = v.sheet or "root"
                result[sheet].append(v)
        return dict(result)

    def filter_by_type(self, type_filter: str) -> list[ERCViolation]:
        """Filter violations by type (partial match on type, description, or type_description)."""
        filter_lower = type_filter.lower()
        return [
            v
            for v in self.violations
            if not v.excluded
            and (
                filter_lower in v.type_str.lower()
                or filter_lower in v.description.lower()
                or filter_lower in v.type_description.lower()
            )
        ]

    def summary(self) -> dict:
        """Generate a summary of the report."""
        by_type = self.violations_by_type()
        return {
            "source_file": self.source_file,
            "kicad_version": self.kicad_version,
            "total_violations": self.violation_count,
            "errors": self.error_count,
            "warnings": self.warning_count,
            "exclusions": self.exclusion_count,
            "by_type": {
                vtype.value: len(violations)
                for vtype, violations in sorted(
                    by_type.items(), key=lambda x: len(x[1]), reverse=True
                )
            },
        }

    def to_dict(self) -> dict:
        """Convert report to dictionary."""
        return {
            "source_file": self.source_file,
            "kicad_version": self.kicad_version,
            "coordinate_units": self.coordinate_units,
            "summary": {
                "errors": self.error_count,
                "warnings": self.warning_count,
                "exclusions": self.exclusion_count,
            },
            "violations": [v.to_dict() for v in self.violations],
        }

    @classmethod
    def load(cls, path: Path | str) -> "ERCReport":
        """Load an ERC report from file (auto-detects format)."""
        path = Path(path)
        content = path.read_text()

        # Detect format - JSON starts with {
        if content.strip().startswith("{"):
            return parse_json_report(content, str(path))
        else:
            return parse_text_report(content, str(path))


def item_position_scale(kicad_version: str) -> float:
    """Sheet millimetres per unit of an ERC JSON item ``pos`` (issue #11811).

    ``kicad-cli sch erc --format json`` writes no violation-level ``pos``; each
    item under ``items`` carries one instead, and the unit of that position
    changed between releases while the report kept saying
    ``"coordinate_units": "mm"``.  Established by running kicad-cli on a
    schematic of known coordinates, per release:

    ========  =======================================================
    Release   Item ``pos`` for the pin end at schematic (160.02, 90.17)
    ========  =======================================================
    8.0.9     (1.6002, 0.9017)
    9.0.9     (1.6002, 0.9017)
    10.0.5    (1.6002, 0.9017)
    10.0.6    (1.6002, 0.9017)
    10.0.7    (160.02, 90.17)
    10.0.8    (160.02, 90.17)
    ========  =======================================================

    10.0.6 is the pinned evidence release.

    Only those six releases were measured.  Any other release is read with
    the scale of the side of 10.0.7 it falls on: ``100.0`` before it, ``1.0``
    from it on.  A report whose ``kicad_version`` is missing or does not read
    as ``major.minor.patch`` is taken at face value.

    Args:
        kicad_version: The report's ``kicad_version`` (``""`` when absent).

    Returns:
        ``100.0`` for releases before 10.0.7, else ``1.0``.
    """
    match = _KICAD_VERSION.search(kicad_version or "")
    if match is None:
        return 1.0
    if tuple(int(part) for part in match.groups()) < _ITEM_POS_IN_MM_FROM:
        return _MM_PER_HUNDREDTH
    return 1.0


def _reported_position(pos: object) -> tuple[float, float] | None:
    """The ``(x, y)`` of a report ``pos`` object, or ``None``."""
    if not isinstance(pos, dict):
        return None
    x, y = pos.get("x"), pos.get("y")
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    return (float(x), float(y))


def _in_mm(position: tuple[float, float], scale: float) -> tuple[float, float]:
    return (
        round(position[0] * scale, _POSITION_DECIMALS),
        round(position[1] * scale, _POSITION_DECIMALS),
    )


def parse_json_report(content: str, source_file: str = "") -> ERCReport:
    """Parse KiCad ERC JSON report.

    KiCad 8+ outputs ERC reports in JSON format with `kicad-cli sch erc --format json`.

    Format:
        {
            "source": "design.kicad_sch",
            "kicad_version": "8.0.0",
            "coordinate_units": "mm",
            "sheets": [
                {
                    "path": "/",
                    "uuid_path": "...",
                    "violations": [
                        {
                            "type": "pin_not_connected",
                            "severity": "error",
                            "description": "...",
                            "pos": {"x": 100, "y": 50},
                            "items": [...],
                            "excluded": false
                        }
                    ]
                }
            ]
        }

    A violation's position is its ``pos`` when it has one, else the ``pos`` of
    its first item converted to sheet millimetres (see
    :func:`item_position_scale`); with neither, the violation has no position
    (issue #11811).
    """
    data = json.loads(content)

    report = ERCReport(
        source_file=data.get("source", source_file),
        kicad_version=data.get("kicad_version", ""),
        coordinate_units=data.get("coordinate_units", "mm"),
    )
    recorded_hash = data.get("schematic_sha256")
    if isinstance(recorded_hash, str) and recorded_hash.strip():
        report.schematic_sha256 = recorded_hash.strip()
    item_scale = item_position_scale(report.kicad_version)

    # Parse violations from all sheets
    for sheet_data in data.get("sheets", []):
        sheet_path = sheet_data.get("path", "")

        for item in sheet_data.get("violations", []):
            type_str = item.get("type", "unknown")
            entries = item.get("items") or []
            item_positions = [
                _in_mm(position, item_scale)
                for entry in entries
                if (position := _reported_position(entry.get("pos"))) is not None
            ]
            violation = _build_violation(
                {
                    "type_str": type_str,
                    "severity": Severity.from_string(item.get("severity", "error")),
                    "description": item.get("description", ""),
                    "sheet": sheet_path,
                    "pos": _reported_position(item.get("pos")),
                    "item_positions": item_positions,
                    "items": [i.get("description", "") for i in entries],
                    "excluded": item.get("excluded", False),
                }
            )
            report.violations.append(violation)

    return report


def parse_text_report(content: str, source_file: str = "") -> ERCReport:
    """Parse KiCad ERC text report (.rpt format).

    Format example:
        ** ERC report for design.kicad_sch **
        ** Created on 2025-01-15 **

        ** Found 5 ERC violations **
        [pin_not_connected]: Unconnected pin
            @(100.0000 mm, 50.0000 mm): Pin 1 of R1

        ** End of Report **
    """
    report = ERCReport(source_file=source_file)
    lines = content.splitlines()

    # Parse header
    source_match = re.search(r"\*\* ERC report for (.+?) \*\*", content)
    if source_match:
        report.source_file = source_match.group(1)

    # Parse violations
    current_violation: dict | None = None

    for line in lines:
        # Skip header lines
        if line.startswith("**"):
            continue

        # Start of new violation: [type]: message
        violation_match = re.match(r"\[(\w+)\]:\s*(.+)", line)
        if violation_match:
            # Save previous violation
            if current_violation:
                report.violations.append(_build_violation(current_violation))

            type_str = violation_match.group(1)
            current_violation = {
                "type_str": type_str,
                "description": violation_match.group(2),
                "severity": Severity.ERROR,
                "sheet": "",
                "pos": None,
                "item_positions": [],
                "items": [],
                "excluded": False,
            }
            continue

        if current_violation is None:
            continue

        # Location line: @(x mm, y mm): description
        loc_match = re.match(r"\s+@\s*\(\s*([\d.]+)\s*mm\s*,\s*([\d.]+)\s*mm\s*\):\s*(.+)", line)
        if loc_match:
            current_violation["item_positions"].append(
                (float(loc_match.group(1)), float(loc_match.group(2)))
            )
            current_violation["items"].append(loc_match.group(3))
            continue

        # Native KiCad uses "; warning", and appends " (excluded)" to an
        # excluded entry's severity line. Older reports may spell out
        # "severity:".
        severity_match = re.fullmatch(
            r"\s*;\s*(error|warning)\s*(\(excluded\))?\s*", line, re.IGNORECASE
        )
        excluded = severity_match is not None and severity_match.group(2) is not None
        if severity_match is None:
            severity_match = re.match(r"\s+severity:\s*(\w+)", line, re.IGNORECASE)
        if severity_match:
            current_violation["severity"] = Severity.from_string(severity_match.group(1))
            current_violation["excluded"] = excluded
            continue

        # Sheet line
        sheet_match = re.match(r"\s+sheet:\s*(.+)", line, re.IGNORECASE)
        if sheet_match:
            current_violation["sheet"] = sheet_match.group(1).strip()

    # Don't forget the last violation
    if current_violation:
        report.violations.append(_build_violation(current_violation))

    return report


def _build_violation(data: dict) -> ERCViolation:
    """Build an ERCViolation from parsed data.

    ``pos`` is the violation's own reported position and ``item_positions``
    those of its items, all in sheet millimetres; the violation sits at the
    former, else at the first item's, else nowhere (issue #11811).
    """
    from kicad_tools.feedback import generate_erc_suggestions

    item_positions = list(data.get("item_positions", []))
    position = data.get("pos")
    if position is None and item_positions:
        position = item_positions[0]

    violation = ERCViolation(
        type=ERCViolationType.from_string(data["type_str"]),
        type_str=data["type_str"],
        severity=data["severity"],
        description=data["description"],
        sheet=data.get("sheet", ""),
        pos_x=position[0] if position is not None else None,
        pos_y=position[1] if position is not None else None,
        items=data.get("items", []),
        excluded=data.get("excluded", False),
        item_positions=item_positions,
    )
    # Generate fix suggestions
    violation.suggestions = generate_erc_suggestions(violation)
    return violation
