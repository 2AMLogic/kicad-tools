"""
Pick-and-place (CPL) file generator for assembly services.

Exports component placement data in manufacturer-specific formats.
"""

from __future__ import annotations

import csv
import io
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from kicad_tools.exceptions import ConfigurationError

from ..schema.bom import purchasing_field

if TYPE_CHECKING:
    from ..schema.pcb import Footprint
    from .rotation_overrides import RotationOverrides


@dataclass
class PlacementData:
    """Component placement data extracted from PCB."""

    reference: str
    value: str
    footprint: str
    x: float  # mm from origin
    y: float  # mm from origin
    rotation: float  # degrees
    layer: str  # F.Cu or B.Cu
    lcsc: str = ""  # LCSC part number, when known (issue #9322)
    # ``centers_by_footprint_mm`` key whose centre placed x/y; "" when the
    # footprint origin or the THT pad centroid did (issue #12144).
    center_key: str = ""


def footprint_lcsc(fp: object) -> str:
    """LCSC part number from a footprint's properties, ``""`` when absent.

    Selection is the PCB BOM reader's (``schema.bom.purchasing_field``: the
    last populated alias in property order wins), so the CPL and BOM name the
    same part (issue #12135).
    """
    props = getattr(fp, "properties", None) or {}
    return purchasing_field({str(k): str(v) for k, v in props.items()}, "LCSC").strip()


@dataclass
class PnPExportConfig:
    """Configuration for pick-and-place export."""

    # Coordinate system adjustments
    x_offset: float = 0.0
    y_offset: float = 0.0
    mirror_x: bool = False
    mirror_y: bool = False

    # Origin handling
    use_aux_origin: bool = True  # Use auxiliary axis origin

    # Filtering
    include_dnp: bool = False
    exclude_tht: bool = False  # Exclude through-hole components from CPL
    top_only: bool = False
    bottom_only: bool = False

    # Rotation adjustment (some assemblers have different 0° reference)
    rotation_offset: float = 0.0
    centers_by_footprint_mm: dict[str, tuple[float, float]] = field(default_factory=dict)


class PnPFormatter(ABC):
    """Abstract base class for pick-and-place formatters."""

    manufacturer_id: str = ""
    manufacturer_name: str = ""

    def __init__(
        self,
        config: PnPExportConfig | None = None,
        rotation_corrections: dict[str, float] | None = None,
        rotation_overrides: RotationOverrides | None = None,
    ):
        self.config = config or PnPExportConfig()
        if rotation_overrides and rotation_overrides.centers_by_footprint_mm:
            self.config = replace(
                self.config,
                centers_by_footprint_mm={
                    **self.config.centers_by_footprint_mm,
                    **rotation_overrides.centers_by_footprint_mm,
                },
            )
        self.rotation_corrections: dict[str, float] = rotation_corrections or {}
        self.catalog_corrections: dict[str, dict[str, float]] = {}
        # Per-project sidecar corrections (issue #9322); take precedence over
        # the footprint-glob table above.
        self.rotation_overrides = rotation_overrides

    @abstractmethod
    def format(self, placements: list[PlacementData]) -> str:
        """Format placement data to manufacturer-specific format."""
        pass

    @abstractmethod
    def get_headers(self) -> list[str]:
        """Get column headers for this format."""
        pass

    def apply_transforms(self, placement: PlacementData) -> PlacementData:
        """Apply coordinate transforms and per-footprint rotation corrections.

        When ``rotation_corrections`` is populated (e.g. from a
        manufacturer preset), the footprint name is matched against the
        correction database and the corresponding offset is added to the
        component rotation **before** the global ``rotation_offset``.

        A per-project sidecar (``rotation_overrides``) is consulted first:
        reference designator, then project LCSC, shipped catalog calibration,
        and finally the footprint table.
        """
        from .rotation_overrides import resolve_rotation_correction

        x = placement.x + self.config.x_offset
        y = placement.y + self.config.y_offset

        if self.config.mirror_x:
            x = -x
        if self.config.mirror_y:
            y = -y

        # Per-footprint rotation correction
        fp_correction, _source = resolve_rotation_correction(
            placement, self.rotation_corrections, self.rotation_overrides, self.catalog_corrections
        )

        rotation = (placement.rotation + fp_correction + self.config.rotation_offset) % 360

        return replace(placement, x=x, y=y, rotation=rotation)

    def filter_placements(self, placements: list[PlacementData]) -> list[PlacementData]:
        """Filter placements based on config."""
        result = placements

        if self.config.top_only:
            result = [p for p in result if p.layer == "F.Cu"]
        elif self.config.bottom_only:
            result = [p for p in result if p.layer == "B.Cu"]

        return result


_JLCPCB_SEEED_HEADERS = ("Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer")


def _format_jlcpcb_seeed_csv(formatter: PnPFormatter, placements: list[PlacementData]) -> str:
    """Write the CPL format shared by JLCPCB and Seeed Fusion."""
    filtered = formatter.filter_placements(placements)

    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(formatter.get_headers())

    for placement in sorted(filtered, key=lambda p: p.reference):
        transformed = formatter.apply_transforms(placement)
        layer = "Top" if transformed.layer == "F.Cu" else "Bottom"
        writer.writerow(
            [
                transformed.reference,
                transformed.value,
                transformed.footprint,
                f"{transformed.x:.4f}mm",
                f"{transformed.y:.4f}mm",
                f"{transformed.rotation:.1f}",
                layer,
            ]
        )

    return output.getvalue()


class JLCPCBPnPFormatter(PnPFormatter):
    """Pick-and-place formatter for JLCPCB assembly service.

    JLCPCB's Economic and Standard PCBA tiers both offer through-hole
    assembly, so through-hole components are included in the CPL by default
    (issue #7239).  Pass ``PnPExportConfig(exclude_tht=True)`` to leave them
    out.
    """

    manufacturer_id = "jlcpcb"
    manufacturer_name = "JLCPCB"

    def __init__(
        self,
        config: PnPExportConfig | None = None,
        rotation_corrections: dict[str, float] | None = None,
        rotation_overrides: RotationOverrides | None = None,
    ):
        from kicad_tools.manufacturers.jlcpcb import CATALOG_ROTATION_CORRECTIONS

        if config is None:
            config = PnPExportConfig(exclude_tht=False)
        super().__init__(config, rotation_corrections, rotation_overrides)
        self.catalog_corrections = CATALOG_ROTATION_CORRECTIONS

    def get_headers(self) -> list[str]:
        """JLCPCB CPL column headers."""
        return list(_JLCPCB_SEEED_HEADERS)

    def format(self, placements: list[PlacementData]) -> str:
        """
        Format CPL for JLCPCB.

        JLCPCB expects:
        - Designator: Reference designator
        - Val: Component value
        - Package: Footprint name
        - Mid X: X coordinate in mm
        - Mid Y: Y coordinate in mm
        - Rotation: Rotation in degrees
        - Layer: Top or Bottom
        """
        return _format_jlcpcb_seeed_csv(self, placements)


class PCBWayPnPFormatter(PnPFormatter):
    """Pick-and-place formatter for PCBWay assembly service."""

    manufacturer_id = "pcbway"
    manufacturer_name = "PCBWay"

    def get_headers(self) -> list[str]:
        """PCBWay CPL column headers."""
        return [
            "Designator",
            "Footprint",
            "Mid X",
            "Mid Y",
            "Ref X",
            "Ref Y",
            "Pad X",
            "Pad Y",
            "Layer",
            "Rotation",
            "Comment",
        ]

    def format(self, placements: list[PlacementData]) -> str:
        """
        Format CPL for PCBWay.

        PCBWay expects more detailed placement info.
        """
        filtered = self.filter_placements(placements)

        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(self.get_headers())

        for placement in sorted(filtered, key=lambda p: p.reference):
            transformed = self.apply_transforms(placement)
            layer = "T" if transformed.layer == "F.Cu" else "B"
            writer.writerow(
                [
                    transformed.reference,
                    transformed.footprint,
                    f"{transformed.x:.4f}",
                    f"{transformed.y:.4f}",
                    f"{transformed.x:.4f}",  # Ref X same as Mid X
                    f"{transformed.y:.4f}",  # Ref Y same as Mid Y
                    f"{transformed.x:.4f}",  # Pad X
                    f"{transformed.y:.4f}",  # Pad Y
                    layer,
                    f"{transformed.rotation:.1f}",
                    transformed.value,
                ]
            )

        return output.getvalue()


class SeeedPnPFormatter(PnPFormatter):
    """Pick-and-place formatter for Seeed Fusion assembly service."""

    manufacturer_id = "seeed"
    manufacturer_name = "Seeed Fusion"

    def get_headers(self) -> list[str]:
        """Seeed Fusion CPL column headers."""
        return list(_JLCPCB_SEEED_HEADERS)

    def format(self, placements: list[PlacementData]) -> str:
        """
        Format CPL for Seeed Fusion.

        Seeed Fusion accepts a standard CSV pick-and-place format
        with millimetre coordinates and Top/Bottom layer designation.
        """
        return _format_jlcpcb_seeed_csv(self, placements)


class GenericPnPFormatter(PnPFormatter):
    """Generic pick-and-place formatter."""

    manufacturer_id = "generic"
    manufacturer_name = "Generic"

    def get_headers(self) -> list[str]:
        """Generic CPL column headers."""
        return ["Ref", "Val", "Package", "PosX", "PosY", "Rot", "Side"]

    def format(self, placements: list[PlacementData]) -> str:
        """Format CPL in generic CSV format."""
        filtered = self.filter_placements(placements)

        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(self.get_headers())

        for placement in sorted(filtered, key=lambda p: p.reference):
            transformed = self.apply_transforms(placement)
            side = "top" if transformed.layer == "F.Cu" else "bottom"
            writer.writerow(
                [
                    transformed.reference,
                    transformed.value,
                    transformed.footprint,
                    f"{transformed.x:.4f}",
                    f"{transformed.y:.4f}",
                    f"{transformed.rotation:.1f}",
                    side,
                ]
            )

        return output.getvalue()


# Registry of available formatters
PNP_FORMATTERS: dict[str, type[PnPFormatter]] = {
    "jlcpcb": JLCPCBPnPFormatter,
    "pcbway": PCBWayPnPFormatter,
    "seeed": SeeedPnPFormatter,
    "generic": GenericPnPFormatter,
}


def get_pnp_formatter(
    manufacturer: str,
    config: PnPExportConfig | None = None,
    rotation_corrections: dict[str, float] | None = None,
    rotation_overrides: RotationOverrides | None = None,
) -> PnPFormatter:
    """
    Get pick-and-place formatter for a manufacturer.

    Args:
        manufacturer: Manufacturer ID (jlcpcb, pcbway, generic)
        config: Export configuration
        rotation_corrections: Per-footprint rotation corrections (pattern -> degrees).
            When provided, these are applied during ``apply_transforms()``.
        rotation_overrides: Per-project sidecar corrections (by reference /
            LCSC); take precedence over ``rotation_corrections`` (issue #9322).

    Returns:
        PnPFormatter for the specified manufacturer

    Raises:
        ValueError: If manufacturer is not supported
    """
    formatter_class = PNP_FORMATTERS.get(manufacturer.lower())
    if formatter_class is None:
        available = list(PNP_FORMATTERS.keys())
        raise ConfigurationError(
            f"Unknown manufacturer: {manufacturer}",
            context={"manufacturer": manufacturer, "available": available},
            suggestions=[f"Use one of: {', '.join(available)}"],
        )
    return formatter_class(config, rotation_corrections, rotation_overrides)


def is_through_hole_footprint(footprint: Footprint) -> bool:
    """Identify components needing through-hole soldering for assembly export.

    Generated/legacy footprints may omit their assembly attribute. Numbered
    plated through-hole pads still require soldering, even on a footprint
    marked SMD. Thermal vias sharing a numbered SMD land, unnumbered
    mechanical holes, and NPTH alignment pegs do not require lead insertion.
    An explicit through-hole attribute remains authoritative without pads.
    """
    pads = getattr(footprint, "pads", ())
    smd_numbers = {pad.number for pad in pads if pad.type == "smd" and pad.number}
    return getattr(footprint, "attr", "") == "through_hole" or any(
        pad.type in ("thru_hole", "through_hole")
        and bool(pad.number)
        and pad.number not in smd_numbers
        for pad in pads
    )


def _tht_centroid_offset(fp: Footprint) -> tuple[float, float]:
    """Board-frame offset (Y down) from a THT footprint origin to its pad-bbox centre.

    JLCPCB defines CPL Mid X / Mid Y as the component centroid, but KiCad
    through-hole footprints (pin headers, terminal blocks) usually put the
    origin on pin 1, so the raw origin lands e.g. 8.89 mm off a 1x8 header
    (issue #7433).  Surface-mount parts are untouched: their origins already
    follow the placement-file convention.  Only numbered pads count, so
    unnumbered NPTH pegs/mounting holes do not skew the centre.
    """
    if not is_through_hole_footprint(fp):
        return (0.0, 0.0)
    from ..core.geometry import rotate_pad_offset

    xs: list[float] = []
    ys: list[float] = []
    for pad in getattr(fp, "pads", ()):
        if not pad.number:
            continue
        rx, ry = rotate_pad_offset(pad.position[0], pad.position[1], fp.rotation)
        w, h = pad.size
        # pad.rotation is absolute; a quarter turn swaps the extents.
        if round(pad.rotation / 90.0) % 2:
            w, h = h, w
        xs += [rx - w / 2, rx + w / 2]
        ys += [ry - h / 2, ry + h / 2]
    if not xs:
        return (0.0, 0.0)
    return ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)


def _pos_frame_xy(
    fp: Footprint,
    config: PnPExportConfig,
    aux_origin: tuple[float, float] | None,
    center: tuple[float, float] | None,
) -> tuple[float, float]:
    """Placement point in KiCad's ``pcb export pos`` frame (Y up).

    *center* is the declared centre in the footprint's library frame; ``None``
    places the footprint origin, or the pad centroid of a through-hole part.

    Matches ``kicad-cli pcb export pos`` with ``--use-drill-file-origin``
    when ``config.use_aux_origin`` is set (the frame the package's Gerbers
    and drill files use), and without it otherwise.  Works from the
    sheet-absolute position so it is independent of Edge.Cuts detection.
    """
    # ``Footprint.position`` is board-relative (sheet coordinates minus the
    # board origin used by Edge.Cuts detection); ``Footprint.sheet_position``
    # adds that origin back, giving the absolute ``(at ...)`` value KiCad's
    # ``pcb export pos`` and the aux/drill origin are measured in.  The two
    # differ only for parsed PCB footprints with a non-zero board origin.
    # Footprint-like objects (the public export entry points accept them)
    # carry no board origin, so ``position`` is already the absolute value
    # and is the correct fallback.
    sheet_pos = getattr(fp, "sheet_position", None)
    xa, ya = sheet_pos if sheet_pos is not None else fp.position
    if center is None:
        dx, dy = _tht_centroid_offset(fp)
    else:
        from ..core.geometry import rotate_pad_offset

        local_x, local_y = center
        dx, dy = rotate_pad_offset(
            local_x, -local_y if fp.layer == "B.Cu" else local_y, fp.rotation
        )
    xa, ya = xa + dx, ya + dy
    if config.use_aux_origin:
        aux_x, aux_y = aux_origin or (0.0, 0.0)
        return xa - aux_x, aux_y - ya
    return xa, -ya


def _placement(
    fp: Footprint,
    config: PnPExportConfig,
    aux_origin: tuple[float, float] | None,
    lcsc_by_reference: dict[str, str],
    package_names: dict[str, str],
) -> PlacementData:
    """One CPL row: the package name it ships under and the centre that places it.

    The row is labelled, and its rotation matched, by the package name the CPL
    ships (the BOM's ``lib:name`` when that qualifies a bare PCB name, issue
    #8569).  The centre is a property of the footprint on the board, so it is
    looked up by the exact PCB name first and only then by the package name
    (issue #12144): two footprints shipped under one package name keep their
    own calibrations.
    """
    package = package_names.get(fp.reference) or fp.name
    centers = config.centers_by_footprint_mm
    center_key = next((name for name in (fp.name, package) if name in centers), None)
    center = None if center_key is None else centers[center_key]
    x, y = _pos_frame_xy(fp, config, aux_origin, center)
    return PlacementData(
        reference=fp.reference,
        value=fp.value,
        footprint=package,
        x=x,
        y=y,
        rotation=fp.rotation,
        layer=fp.layer,
        lcsc=lcsc_by_reference.get(fp.reference) or footprint_lcsc(fp),
        center_key=center_key or "",
    )


def extract_placements(
    footprints: list[Footprint],
    config: PnPExportConfig | None = None,
    aux_origin: tuple[float, float] | None = None,
    lcsc_by_reference: dict[str, str] | None = None,
    package_names: dict[str, str] | None = None,
) -> list[PlacementData]:
    """
    Extract placement data from PCB footprints.

    Coordinates are emitted in the frame of ``kicad-cli pcb export pos``:
    sheet-absolute, Y up, relative to the aux (drill/place) origin when
    ``config.use_aux_origin`` is True (the default).

    Args:
        footprints: List of Footprint objects from PCB
        config: Optional export config for filtering (exclude_tht, include_dnp)
        aux_origin: Aux axis origin (sheet mm); ``None`` means (0, 0)
        lcsc_by_reference: LCSC numbers from the BOM (reference -> part), which
            win over the footprint's own property so the CPL keys on the same
            part the BOM orders (issue #9322)
        package_names: Package name the CPL ships per reference, where it
            differs from the PCB footprint name (issue #8569).  A declared
            centre still matches the PCB name first (issue #12144)

    Returns:
        List of PlacementData for assembly
    """
    config = config or PnPExportConfig()
    lcsc_by_reference = lcsc_by_reference or {}
    package_names = package_names or {}
    placements = []
    for fp in footprints:
        # Skip footprints excluded from position files
        if getattr(fp, "exclude_from_pos_files", False):
            continue

        # Skip DNP (Do Not Place) footprints unless explicitly included
        if not config.include_dnp and getattr(fp, "dnp", False):
            continue

        # Skip through-hole footprints when exclude_tht is enabled
        if config.exclude_tht and is_through_hole_footprint(fp):
            continue

        placements.append(_placement(fp, config, aux_origin, lcsc_by_reference, package_names))

    return placements


def _ref_sort_key(reference: str) -> tuple[str, int, str]:
    """Natural sort key for reference designators (R6 before R20)."""
    match = re.match(r"([A-Za-z_]*)(\d*)(.*)", reference)
    if match is None:  # pragma: no cover - regex always matches
        return (reference, -1, "")
    prefix, digits, rest = match.groups()
    return (prefix, int(digits) if digits else -1, rest)


def extract_tht_exclusions(
    footprints: list[Footprint],
    config: PnPExportConfig | None = None,
    aux_origin: tuple[float, float] | None = None,
    package_names: dict[str, str] | None = None,
) -> list[PlacementData]:
    """Return the through-hole placements the CPL's THT filter drops.

    These are the components an SMT-only assembler must hand-solder
    (or wave/selective-solder): they are present on the board and in
    the BOM, but :func:`extract_placements` omits them from the
    pick-and-place file when ``config.exclude_tht`` is enabled.

    The same pre-filters as :func:`extract_placements` apply
    (``exclude_from_pos_files``, DNP), so the returned set is exactly
    the difference between the unfiltered and THT-filtered CPLs.

    Args:
        footprints: List of Footprint objects from PCB
        config: Effective export config.  When ``exclude_tht`` is
            False (or config is None), no parts are excluded from the
            CPL, so this returns an empty list.
        aux_origin: Aux axis origin (sheet mm), as for :func:`extract_placements`
        package_names: Package name per reference, as for :func:`extract_placements`

    Returns:
        PlacementData for each excluded THT component, in natural
        reference order (R6 before R20).
    """
    config = config or PnPExportConfig()
    if not config.exclude_tht:
        return []
    package_names = package_names or {}

    excluded = []
    for fp in footprints:
        if getattr(fp, "exclude_from_pos_files", False):
            continue
        if not config.include_dnp and getattr(fp, "dnp", False):
            continue
        if not is_through_hole_footprint(fp):
            continue

        excluded.append(_placement(fp, config, aux_origin, {}, package_names))

    return sorted(excluded, key=lambda p: _ref_sort_key(p.reference))


def group_tht_exclusions(placements: list[PlacementData]) -> list[dict]:
    """Group excluded THT placements for report/README presentation.

    Groups by (value, footprint) and returns BOM-style rows::

        [{"value": ..., "footprint": ..., "qty": N, "refs": "D1, D2"}]

    Rows are ordered by the natural sort key of each group's first
    reference, and references within a row are naturally sorted.
    """
    groups: dict[tuple[str, str], list[str]] = {}
    for p in placements:
        groups.setdefault((p.value, p.footprint), []).append(p.reference)

    rows = []
    for (value, footprint), refs in groups.items():
        refs_sorted = sorted(refs, key=_ref_sort_key)
        rows.append(
            {
                "value": value,
                "footprint": footprint,
                "qty": len(refs_sorted),
                "refs": ", ".join(refs_sorted),
            }
        )

    rows.sort(key=lambda row: _ref_sort_key(row["refs"].split(", ")[0]))
    return rows


def get_aux_origin(pcb_path: str | Path) -> tuple[float, float]:
    """Read auxiliary axis origin from PCB setup section.

    The auxiliary axis origin is set by the user in KiCad (Place -> Drill/Place
    File Origin) and is used as the coordinate reference for manufacturing
    output files (Gerbers, drill files, pick-and-place).

    Args:
        pcb_path: Path to the .kicad_pcb file

    Returns:
        Tuple (x, y) of the auxiliary origin in mm, or (0.0, 0.0) if not set.
    """
    from ..schema.pcb import PCB

    pcb = PCB.load(pcb_path)
    setup = pcb.setup
    return _aux_origin_of(setup)


def _aux_origin_of(setup: object | None) -> tuple[float, float]:
    """Aux origin from a PCB setup, (0, 0) when missing or malformed."""
    origin = getattr(setup, "aux_axis_origin", None)
    if not origin or len(origin) != 2:
        return (0.0, 0.0)
    return (float(origin[0]), float(origin[1]))


def export_pnp(
    footprints: list[Footprint],
    manufacturer: str = "generic",
    config: PnPExportConfig | None = None,
    pcb_path: str | Path | None = None,
    rotation_corrections: dict[str, float] | None = None,
    aux_origin: tuple[float, float] | None = None,
    rotation_overrides: RotationOverrides | None = None,
    lcsc_by_reference: dict[str, str] | None = None,
) -> str:
    """
    Export pick-and-place file.

    Coordinates are in the frame of ``kicad-cli pcb export pos``: sheet
    absolute, Y up, relative to the aux origin when ``config.use_aux_origin``
    is True -- the same frame as the Gerbers/drill files in the package.

    Args:
        footprints: List of Footprint objects from PCB
        manufacturer: Manufacturer ID
        config: Export configuration
        pcb_path: Optional path to the .kicad_pcb file. When provided and
            ``aux_origin`` is not, the auxiliary axis origin is read from it.
        rotation_corrections: Per-footprint rotation corrections
            (pattern -> degrees).  When provided, these are applied
            during formatting via ``PnPFormatter.apply_transforms()``.
        aux_origin: Aux axis origin (sheet mm).  Overrides ``pcb_path``;
            with neither, (0, 0) is used (KiCad's default).
        rotation_overrides: Per-project sidecar corrections by reference /
            LCSC (issue #9322); take precedence over ``rotation_corrections``.
        lcsc_by_reference: BOM LCSC numbers (reference -> part) for sidecar
            ``by_lcsc`` lookups; the footprint's LCSC property is the fallback.

    Returns:
        Formatted CPL as CSV string
    """
    # Resolve the effective config through the formatter FIRST so
    # manufacturer defaults (e.g., a fab that defaults to exclude_tht=True)
    # apply regardless of which branch below runs.  The formatter is the
    # single source of truth for the effective config; synthesizing a
    # config here would silently drop those defaults (issue #3618).
    formatter = get_pnp_formatter(manufacturer, config, rotation_corrections, rotation_overrides)
    config = formatter.config

    if aux_origin is None and pcb_path is not None and config.use_aux_origin:
        aux_origin = get_aux_origin(pcb_path)

    placements = extract_placements(footprints, formatter.config, aux_origin, lcsc_by_reference)
    return formatter.format(placements)


def count_rotation_corrections(
    footprints: list[Footprint],
    manufacturer: str = "generic",
    config: PnPExportConfig | None = None,
    rotation_corrections: dict[str, float] | None = None,
    rotation_overrides: RotationOverrides | None = None,
    lcsc_by_reference: dict[str, str] | None = None,
) -> int:
    """Count CPL placements whose rotation is shifted by a correction.

    Uses the same effective config and placement filters as :func:`export_pnp`
    (THT/DNP/layer filtering), so the count covers exactly the rows written to
    the CPL where the resolved sidecar, catalog or footprint correction is non-zero.
    """
    from .rotation_overrides import resolve_rotation_correction

    formatter = get_pnp_formatter(manufacturer, config, rotation_corrections, rotation_overrides)
    if not (
        formatter.rotation_corrections
        or formatter.rotation_overrides
        or formatter.catalog_corrections
    ):
        return 0
    placements = formatter.filter_placements(
        extract_placements(footprints, formatter.config, lcsc_by_reference=lcsc_by_reference)
    )
    return sum(
        1
        for p in placements
        if resolve_rotation_correction(
            p,
            formatter.rotation_corrections,
            formatter.rotation_overrides,
            formatter.catalog_corrections,
        )[0]
        != 0
    )
