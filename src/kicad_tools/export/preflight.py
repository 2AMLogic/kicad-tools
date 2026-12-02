"""
Pre-flight validation checklist for manufacturing export.

Validates PCB design readiness before generating manufacturing packages.
Each check returns OK/WARN/FAIL status. Any FAIL blocks the export.

Example::

    checker = PreflightChecker(
        pcb_path="board.kicad_pcb",
        schematic_path="board.kicad_sch",
        manufacturer="jlcpcb",
    )
    results = checker.run_all()
    for r in results:
        print(f"[{r.status}] {r.name}: {r.message}")

    if checker.has_failures(results):
        print("Export blocked!")
"""

from __future__ import annotations

import contextlib
import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .bom_spec_overlay import AssemblySpecErrors, expand_ref_range
from .pnp import _ref_sort_key, is_through_hole_footprint

if TYPE_CHECKING:
    from shapely.geometry.base import BaseGeometry  # type: ignore[import-untyped]

    from ..drc.violation import DRCViolation
    from ..manufacturers.base import AssemblyCapabilities, ManufacturerProfile
    from ..parts.cache import PartsCache
    from ..parts.jlcparts_catalog import JlcpartsCatalog
    from ..schema.pcb import PCB, Footprint, Pad
    from ..spec.schema import (
        BOMEntry,
        DimensionLimits,
        FinishedBoardThicknessTolerance,
        FinishedHoleGuarantee,
        FinishedSlotTolerance,
        HolePositionTolerance,
        LandBox,
        LeadFormProfile,
        LeadProfile,
        MountingHoleDeclaration,
        NoLeadPad,
        ProjectSpec,
        SmdDrawingLimits,
        SmdLandDimensionLimit,
        SmdLandPattern,
        SmdNumberedLimits,
        SmdNumberedPad,
        SmdPadTarget,
        SmdPasteAperture,
        SmdPasteTarget,
        SmdStencilWindow,
        StraightLeadPitch,
        WireTermination,
    )

logger = logging.getLogger(__name__)


@dataclass
class PreflightResult:
    """Result of a single pre-flight check."""

    name: str
    status: Literal["OK", "WARN", "FAIL"]
    message: str
    details: str = ""
    # Optional machine-readable record (Issue #8807): ``bom_lcsc_stock`` stores
    # its per-part observations so a later ``--verify`` can re-evaluate them,
    # and (Issue #10386) where on this host its lookups reached.
    data: dict | None = None
    # The simulation README identifies the DRC producer from the parsed report.
    # Keep that context out of the published preflight record.
    drc_report_source: str | None = field(default=None, kw_only=True, repr=False, compare=False)

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        d: dict = {
            "name": self.name,
            "status": self.status,
            "message": self.message,
        }
        if self.details:
            d["details"] = self.details
        if self.data is not None:
            d["data"] = self.data
        return d


def _describe_drc_finding(v: DRCViolation) -> str:
    """One-line description of a DRC finding for preflight ``details``.

    KiCad's ``unconnected_items`` description is a generic "Missing
    connection between items", so opens also name the items they join.
    """
    from ..drc.violation import ViolationType

    text = f"{v.type_str}: {v.message}"
    if v.type == ViolationType.UNCONNECTED_ITEMS and v.items:
        text += f" ({' / '.join(v.items[:2])})"
    return text


def report_source_mismatch(
    recorded_source: str | None,
    target: Path | str | None,
    *,
    require_suffix: str | None = None,
) -> str | None:
    """Return the report's recorded source basename when it names another file.

    A DRC/ERC report records which board/schematic it was generated for
    (kicad-cli ``source``, kct-check ``file``, the text-report header).  A
    report generated for a *different* file -- e.g. the ``*_routed.kicad_pcb``
    sibling's ``drc_report.json`` sitting next to the unrouted board -- is no
    evidence about the file being exported (issue #7091).

    Only basenames are compared: recorded sources may be absolute paths from
    another host or cwd-relative (#6532), and may use either path separator.

    Args:
        recorded_source: The source path recorded inside the report.
        target: The file the caller is checking (PCB or schematic).
        require_suffix: When given, only compare if the recorded source ends
            with this suffix (case-insensitive).  ``ERCReport.source_file``
            falls back to the report's *own* path when the JSON has no
            ``source``, so the ERC caller passes ``".kicad_sch"`` to avoid
            mistaking that fallback for a recorded source.

    Returns:
        The recorded source's basename when it differs from ``target``'s,
        else ``None`` (match, no recorded source, or nothing to compare).
    """
    if not recorded_source or target is None:
        return None
    recorded_name = re.split(r"[\\/]", recorded_source.strip())[-1]
    if not recorded_name:
        return None
    if require_suffix is not None and not recorded_name.lower().endswith(require_suffix.lower()):
        return None
    target_name = Path(target).name
    if recorded_name == target_name:
        return None
    return recorded_name


# Relative tolerance: JLCPCB publishes finished 0.5 oz inner copper as 0.0152 mm
# (0.434 oz at 0.035 mm/oz), https://jlcpcb.com/impedance.  15% still keeps
# 0.5 / 1 / 2 oz distinct.
_COPPER_OZ_REL_TOL = 0.15


def _oz_close(a: float, b: float) -> bool:
    return abs(a - b) <= _COPPER_OZ_REL_TOL * b


def _fmt_oz(oz: float | None) -> str:
    return "n/a" if oz is None else f"{oz:g} oz"


def resolve_dfm_table(
    manufacturer: str,
    layers: int,
    outer_oz: float | None,
    inner_oz: float | None,
    construction: str | None,
) -> dict:
    """The DFM threshold entry an export of this stackup resolves (Issue #10925).

    Mirrors ``kct check``'s lookup: a recognised ``construction`` is tried first
    and exactly, otherwise the declared weights snap as before.  The receipt
    names the construction and the resolved entry key so the package says
    which process table its floors came from; ``entry`` is ``None`` for a
    stackup the table does not cover.  Never raises.
    """
    receipt: dict = {"version": None, "construction": construction, "entry": None}
    try:
        from ..manufacturers import get_profile

        profile = get_profile(manufacturer)
        table = profile.dfm_thresholds
        if table is None:
            receipt["reason"] = f"no table for {manufacturer}"
            return receipt
        receipt["version"] = table.version
        # Same key ``kct check`` builds (``_dfm_stackup_args``): an undeclared
        # outer weight is 1 oz, a two-layer board has no inner copper, and an
        # undeclared multilayer inner weight is the profile's default for that
        # layer count (not 0), so check and export resolve the same entry.
        eff_outer = outer_oz if outer_oz is not None else 1.0
        if layers <= 2:
            eff_inner = 0.0
        elif inner_oz is not None:
            eff_inner = inner_oz
        else:
            eff_inner = profile.get_design_rules(layers, eff_outer).inner_copper_oz
        entry = profile.get_dfm_entry(layers, eff_outer, eff_inner, construction=construction)
        if entry is not None:
            receipt["entry"] = entry.key
            receipt["resolved_by"] = "construction" if entry.construction else "weight"
            receipt["unsourced"] = list(entry.unsourced_thresholds)
        elif construction is not None:
            receipt["resolved_by"] = "weight"
    except Exception as e:  # noqa: BLE001 - a receipt must never block an export
        logger.debug("Could not resolve the DFM table entry: %s", e)
    return receipt


def resolve_ordered_copper(pcb: PCB, manufacturer: str) -> dict:
    """Compare the board's declared stackup copper with what the fab provides.

    Issue #7209: the ampacity gate reads copper weight from the board stackup,
    while the order is built from the fab profile.  This reconciles the two.

    Returns a dict with ``layers``, ``stackup_outer_oz`` / ``stackup_inner_oz``
    (``None`` when the board declares no usable stackup), ``profile_options``
    (list of ``[outer, inner]`` the fab offers for this layer count at the
    board's declared thickness: ``design_rules`` builds plus any thickness-keyed
    ``copper_orders_by_size`` builds), ``board_thickness_mm``,
    ``ordered_outer_oz`` / ``ordered_inner_oz`` (the matched option, else
    ``None``) and ``status``: ``match`` | ``mismatch`` | ``undeclared`` |
    ``unknown``.  ``construction`` (Issue #10925) is the factory construction
    the board's explicit stackup recognises as (``None`` for any other board),
    and ``dfm_table`` the DFM threshold entry that construction resolves.  When
    the matched option is a thickness-keyed order, ``source`` /
    ``source_verified`` cite where and when its capability was read; both keys
    are omitted when it records no provenance (Issue #10983).  Never raises.
    """
    info: dict = {
        "layers": None,
        "stackup_outer_oz": None,
        "stackup_inner_oz": None,
        "profile_options": [],
        "board_thickness_mm": None,
        "ordered_outer_oz": None,
        "ordered_inner_oz": None,
        "status": "unknown",
        "construction": None,
        "dfm_table": None,
    }
    try:
        from ..manufacturers import get_profile
        from ..physics.stackup import Stackup

        layers = len(pcb.copper_layers)
        info["layers"] = layers
        profile = get_profile(manufacturer)
        info["board_thickness_mm"] = pcb.general_thickness
        options = profile.copper_options(layers, pcb.general_thickness)
        info["profile_options"] = [list(o) for o in options]
        derived = Stackup.from_pcb(pcb).outer_inner_copper_oz()
    except Exception as e:  # noqa: BLE001 - preflight must not crash on a stackup quirk
        logger.debug("Could not resolve stackup copper: %s", e)
        return info

    # ``--mfr jlc`` is an alias of ``jlcpcb``: gate on the canonical id so both
    # spellings record the same construction and DFM entry (Issue #10925).
    from ..manufacturers import canonical_manufacturer_id

    manufacturer = canonical_manufacturer_id(manufacturer)
    if manufacturer in ("jlcpcb", "jlcpcb-tier1"):
        from .stackup import recognize_named_construction

        info["construction"] = recognize_named_construction(pcb)
    info["dfm_table"] = resolve_dfm_table(
        manufacturer,
        layers,
        derived[0] if derived else None,
        derived[1] if derived else None,
        info["construction"],
    )

    def _cite_source(option: tuple[float, float]) -> None:
        entry = profile.copper_order_entry(layers, option, info["board_thickness_mm"])
        if entry is None:
            return
        if entry.source_url:
            info["source"] = entry.source_url
        if entry.verified_on:
            info["source_verified"] = entry.verified_on

    if not options:
        return info  # profile has no entry for this layer count: nothing to compare
    if derived is None or (derived[0] is None and derived[1] is None):
        # Profile default applies: the first entry is what gets ordered.
        info["ordered_outer_oz"], info["ordered_inner_oz"] = options[0]
        _cite_source(options[0])
        info["status"] = "undeclared"
        return info

    outer, inner = derived
    info["stackup_outer_oz"], info["stackup_inner_oz"] = outer, inner
    for opt_outer, opt_inner in options:
        outer_ok = outer is None or _oz_close(outer, opt_outer)
        # opt_inner == 0 means the profile entry has no inner layers (2-layer).
        inner_ok = inner is None or opt_inner <= 0 or _oz_close(inner, opt_inner)
        if outer_ok and inner_ok:
            info["ordered_outer_oz"], info["ordered_inner_oz"] = opt_outer, opt_inner
            _cite_source((opt_outer, opt_inner))
            info["status"] = "match"
            return info
    info["status"] = "mismatch"
    return info


# ---------------------------------------------------------------------------
# Through-hole lead fit (Issue #10299)
# ---------------------------------------------------------------------------

# Reported margins are rounded to 3 decimals for display; pass/fail verdicts
# use the unrounded values so a -0.0004 mm interference still fails.
_LEAD_MARGIN_DECIMALS = 3
_DECIMAL_PI = Decimal("3.141592653589793238462643383")


def _lead_form_record(form: LeadFormProfile) -> dict:
    """Serialized form of a declared lead-forming profile (Issue #11491)."""
    rec: dict = {"kind": form.kind}
    if form.kind == "two_bend_offset":
        rec["bend_angle_deg"] = form.bend_angle_deg
        rec["bend_radius_mm"] = form.bend_radius_mm
        rec["transverse_offset_mm"] = form.transverse_offset_mm
        rec["upper_straight_mm"] = (
            form.upper_straight_mm if form.upper_straight_mm is not None else 0.0
        )
        if form.bend_plane is not None:
            rec["bend_plane"] = form.bend_plane
        if form.bend_slot_angle_deg is not None:
            rec["bend_slot_angle_deg"] = form.bend_slot_angle_deg
    if form.source is not None:
        rec["source"] = form.source
    return rec


def _lead_record(profile: LeadProfile) -> dict:
    """Serialized form of a declared lead profile (dimensions + source)."""
    rec: dict = {"shape": profile.shape, "source": profile.source}
    if profile.shape == "round":
        rec["diameter_mm"] = profile.diameter_mm
    else:
        rec["width_mm"] = profile.width_mm
        rec["thickness_mm"] = profile.thickness_mm
        if profile.slot_angle_deg is not None:
            rec["slot_angle_deg"] = profile.slot_angle_deg
    if profile.min_free_length_mm is not None:
        rec["min_free_length_mm"] = profile.min_free_length_mm
    if profile.standoff_mm is not None:
        rec["standoff_mm"] = profile.standoff_mm
    if profile.form is not None:
        rec["form"] = _lead_form_record(profile.form)
    return rec


def _cos_sin_deg_decimal(angle_deg: float) -> tuple[Decimal, Decimal]:
    """Return ``(cos, sin)`` in ``Decimal``, exact at cardinal angles."""
    if angle_deg in (0, 180):
        return (Decimal(1) if angle_deg == 0 else Decimal(-1)), Decimal(0)
    if angle_deg == 90:
        return Decimal(0), Decimal(1)
    radians = math.radians(angle_deg)
    return Decimal(str(math.cos(radians))), Decimal(str(math.sin(radians)))


def _cos_sin_deg_float(angle_deg: float) -> tuple[float, float]:
    """Return ``(cos, sin)`` as floats, exact at cardinal angles."""
    if angle_deg == 0:
        return 1.0, 0.0
    if angle_deg == 180:
        return -1.0, 0.0
    if angle_deg == 90:
        return 0.0, 1.0
    radians = math.radians(angle_deg)
    return math.cos(radians), math.sin(radians)


def _resolve_board_thickness_mm(
    pcb: PCB, order_thickness_mm: float | None
) -> tuple[Decimal | None, str | None, str | None]:
    """Resolve nominal finished PCB thickness without fabricating a default (Issue #11491).

    Precedence mirrors ``creepage.engine._board_thickness_mm``:
    ``order_thickness_mm`` > unambiguous PCB ``setup.stackup`` / ``general_thickness``.
    Returns ``(thickness_mm, source, reason_if_unavailable)``.
    """
    stackup = getattr(getattr(pcb, "setup", None), "stackup", None) or []
    total = Decimal(0)
    for stratum in stackup:
        raw_t = getattr(stratum, "thickness", None)
        if raw_t is not None and math.isfinite(float(raw_t)):
            total += Decimal(str(raw_t))
    has_stackup = total > 0
    general_raw = getattr(pcb, "general_thickness", None)
    general: Decimal | None = None
    if general_raw is not None and math.isfinite(float(general_raw)) and float(general_raw) > 0:
        general = Decimal(str(general_raw))

    if order_thickness_mm is not None:
        return Decimal(str(order_thickness_mm)), "order", None

    if general is not None and has_stackup and abs(total - general) > Decimal("1e-9"):
        return (
            None,
            None,
            (
                f"conflicting PCB board thickness declarations "
                f"(general_thickness {float(general):.3f} mm vs "
                f"setup.stackup {float(total):.3f} mm); "
                "declare requirements.manufacturing.order_thickness_mm to disambiguate"
            ),
        )
    if has_stackup:
        return total, "stackup", None
    if general is not None:
        return general, "general", None
    return (
        None,
        None,
        "no board thickness declared (neither order_thickness_mm nor PCB general/stackup thickness)",
    )


@dataclass(frozen=True)
class _TwoBendKinematics:
    """Exact S-jog centerline geometry for ``LeadFormProfile(kind='two_bend_offset')``."""

    theta_rad: Decimal
    cos_t: Decimal
    sin_t: Decimal
    radius: Decimal
    offset: Decimal
    standoff: Decimal
    upper_straight: Decimal
    l_mid: Decimal
    dz_jog: Decimal
    ds_jog: Decimal
    extra_developed_length: Decimal
    z_bend2_end: Decimal


def _two_bend_kinematics(form: LeadFormProfile, standoff_mm: float) -> _TwoBendKinematics:
    assert form.bend_angle_deg is not None
    assert form.bend_radius_mm is not None
    assert form.transverse_offset_mm is not None
    cos_t, sin_t = _cos_sin_deg_decimal(form.bend_angle_deg)
    theta_rad = Decimal(str(form.bend_angle_deg)) * _DECIMAL_PI / Decimal(180)
    radius = Decimal(str(form.bend_radius_mm))
    offset = Decimal(str(form.transverse_offset_mm))
    standoff = Decimal(str(standoff_mm))
    upper_straight = Decimal(str(form.upper_straight_mm or 0.0))
    l_mid_raw = (offset - Decimal(2) * radius * (Decimal(1) - cos_t)) / sin_t
    l_mid = max(Decimal(0), l_mid_raw)
    dz_jog = Decimal(2) * radius * sin_t + l_mid * cos_t
    ds_jog = Decimal(2) * radius * theta_rad + l_mid
    extra_dev = ds_jog - dz_jog
    z_bend2_end = -standoff + upper_straight + dz_jog
    return _TwoBendKinematics(
        theta_rad=theta_rad,
        cos_t=cos_t,
        sin_t=sin_t,
        radius=radius,
        offset=offset,
        standoff=standoff,
        upper_straight=upper_straight,
        l_mid=l_mid,
        dz_jog=dz_jog,
        ds_jog=ds_jog,
        extra_developed_length=extra_dev,
        z_bend2_end=z_bend2_end,
    )


def _two_bend_tip_state(
    kin: _TwoBendKinematics, free_length: Decimal
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Return ``(u_tip, z_tip, sin_alpha, cos_alpha)`` at arc-length ``free_length``."""
    z0 = -kin.standoff
    z1 = z0 + kin.upper_straight
    s1 = kin.upper_straight
    s2 = s1 + kin.radius * kin.theta_rad
    s3 = s2 + kin.l_mid
    s4 = s3 + kin.radius * kin.theta_rad
    if free_length <= s1:
        return -kin.offset, z0 + free_length, Decimal(0), Decimal(1)
    if free_length <= s2:
        alpha = float((free_length - s1) / kin.radius)
        ca, sa = Decimal(str(math.cos(alpha))), Decimal(str(math.sin(alpha)))
        return -kin.offset + kin.radius * (Decimal(1) - ca), z1 + kin.radius * sa, sa, ca
    u2 = -kin.offset + kin.radius * (Decimal(1) - kin.cos_t)
    z2 = z1 + kin.radius * kin.sin_t
    if free_length <= s3:
        t = free_length - s2
        return u2 + t * kin.sin_t, z2 + t * kin.cos_t, kin.sin_t, kin.cos_t
    if free_length < s4:
        alpha = float(kin.theta_rad - (free_length - s3) / kin.radius)
        ca, sa = Decimal(str(math.cos(alpha))), Decimal(str(math.sin(alpha)))
        return -kin.radius + kin.radius * ca, kin.z_bend2_end - kin.radius * sa, sa, ca
    return Decimal(0), kin.z_bend2_end + (free_length - s4), Decimal(0), Decimal(1)


def _fiber_u_bounds(
    rho: float,
    kin: _TwoBendKinematics,
    free_length: float,
    z_lo: float,
    z_hi: float,
) -> tuple[float, float] | None:
    """Exact ``(u_min, u_max)`` of the offset fiber ``rho`` within ``z in [z_lo, z_hi]``."""
    theta = float(kin.theta_rad)
    cos_t = float(kin.cos_t)
    sin_t = float(kin.sin_t)
    r_bend = float(kin.radius)
    offset = float(kin.offset)
    standoff = float(kin.standoff)
    l_up = float(kin.upper_straight)
    l_mid = float(kin.l_mid)

    z0 = -standoff
    z1 = z0 + l_up
    z2 = z1 + r_bend * sin_t
    z4 = float(kin.z_bend2_end)
    u_c1, z_c1 = -offset + r_bend, z1
    u2 = -offset + r_bend * (1.0 - cos_t)
    u_c2, z_c2 = -r_bend, z4

    s1 = l_up
    s2 = s1 + r_bend * theta
    s3 = s2 + l_mid
    s4 = s3 + r_bend * theta

    us: list[float] = []
    eps = 1e-12

    def add_if_in_z(u: float, z: float) -> None:
        if z_lo - eps <= z <= z_hi + eps:
            us.append(u)

    def clip_line(u_a: float, z_a: float, u_b: float, z_b: float) -> None:
        add_if_in_z(u_a, z_a)
        add_if_in_z(u_b, z_b)
        dz = z_b - z_a
        if abs(dz) > eps:
            for zc in (z_lo, z_hi):
                frac = (zc - z_a) / dz
                if -eps <= frac <= 1.0 + eps:
                    f = min(1.0, max(0.0, frac))
                    us.append(u_a + f * (u_b - u_a))

    if free_length > 0.0 and s1 > 0.0:
        s_end = min(free_length, s1)
        clip_line(-offset + rho, z0, -offset + rho, z0 + s_end)

    if free_length > s1:
        a_max = min(theta, (free_length - s1) / r_bend)
        r1 = r_bend - rho
        for a in (0.0, a_max):
            add_if_in_z(u_c1 - r1 * math.cos(a), z_c1 + r1 * math.sin(a))
        if r1 > eps:
            sin_amax = math.sin(a_max)
            for zc in (z_lo, z_hi):
                s_val = (zc - z_c1) / r1
                if -eps <= s_val <= sin_amax + eps:
                    a = math.asin(min(1.0, max(0.0, s_val)))
                    if a <= a_max + eps:
                        us.append(u_c1 - r1 * math.cos(min(a, a_max)))

    if free_length > s2 and l_mid > 0.0:
        t_max = min(l_mid, free_length - s2)
        clip_line(
            u2 + rho * cos_t,
            z2 - rho * sin_t,
            u2 + t_max * sin_t + rho * cos_t,
            z2 + t_max * cos_t - rho * sin_t,
        )

    if free_length > s3:
        a_min = max(0.0, theta - (free_length - s3) / r_bend)
        r2 = r_bend + rho
        for a in (a_min, theta):
            add_if_in_z(u_c2 + r2 * math.cos(a), z_c2 - r2 * math.sin(a))
        if r2 > eps:
            sin_amin = math.sin(a_min)
            for zc in (z_lo, z_hi):
                s_val = (z_c2 - zc) / r2
                if sin_amin - eps <= s_val <= sin_t + eps:
                    a = math.asin(min(1.0, max(0.0, s_val)))
                    if a_min - eps <= a <= theta + eps:
                        us.append(u_c2 + r2 * math.cos(min(theta, max(a_min, a))))

    if free_length > s4:
        clip_line(rho, z4, rho, z4 + (free_length - s4))

    if not us:
        return None
    return min(us), max(us)


def _rectangular_swept_u_bounds(
    half_u: float,
    kin: _TwoBendKinematics,
    free_length: Decimal,
    z_lo: float,
    z_hi: float,
) -> tuple[float, float] | None:
    """Exact ``(u_min, u_max)`` of the 2D swept rectangular lead strip in ``z in [z_lo, z_hi]``."""
    free_f = float(free_length)
    us: list[float] = []
    eps = 1e-12

    for rho in (-half_u, half_u):
        bounds = _fiber_u_bounds(rho, kin, free_f, z_lo, z_hi)
        if bounds is not None:
            us.extend(bounds)

    # Clip both end caps (start cap at s=0 and tip cap at s=free_length).
    def clip_cap(u_a: float, z_a: float, u_b: float, z_b: float) -> None:
        if z_lo - eps <= z_a <= z_hi + eps:
            us.append(u_a)
        if z_lo - eps <= z_b <= z_hi + eps:
            us.append(u_b)
        dz = z_b - z_a
        if abs(dz) > eps:
            for zc in (z_lo, z_hi):
                frac = (zc - z_a) / dz
                if -eps <= frac <= 1.0 + eps:
                    f = min(1.0, max(0.0, frac))
                    us.append(u_a + f * (u_b - u_a))

    z0 = -float(kin.standoff)
    offset = float(kin.offset)
    clip_cap(-offset - half_u, z0, -offset + half_u, z0)

    u_tip, z_tip, sin_a, cos_a = _two_bend_tip_state(kin, free_length)
    u_tf, z_tf, sa_f, ca_f = float(u_tip), float(z_tip), float(sin_a), float(cos_a)
    clip_cap(
        u_tf - half_u * ca_f,
        z_tf + half_u * sa_f,
        u_tf + half_u * ca_f,
        z_tf - half_u * sa_f,
    )

    if not us:
        return None
    return min(us), max(us)


def _point_slot_wall_clearance(x: float, y: float, minor: float, major: float) -> float:
    """Signed distance from point ``(x, y)`` in slot frame to capsule wall."""
    radius = minor / 2.0
    half_segment = (major - minor) / 2.0
    cap_dx = max(0.0, abs(x) - half_segment)
    return radius - math.hypot(cap_dx, y)


def _swept_rectangular_clearance(
    u_min: float,
    u_max: float,
    half_v: float,
    hole_shape: str,
    *,
    hole_diameter: float | None = None,
    slot_axes: tuple[float, float] | None = None,
    slot_angle_deg: float | None = None,
    bend_plane: str | None = None,
) -> float:
    """Minimum wall clearance of swept rectangle ``[u_min, u_max] x [-half_v, +half_v]``."""
    if hole_shape == "round":
        assert hole_diameter is not None
        max_u = max(abs(u_min), abs(u_max))
        return hole_diameter / 2.0 - math.hypot(max_u, half_v)
    assert slot_axes is not None and slot_angle_deg is not None and bend_plane is not None
    minor, major = sorted(slot_axes)
    cos_p, sin_p = _cos_sin_deg_float(slot_angle_deg)
    best = float("inf")
    for u in (u_min, u_max):
        for v in (-half_v, half_v):
            if bend_plane == "thickness":
                x = v * cos_p - u * sin_p
                y = v * sin_p + u * cos_p
            else:
                x = u * cos_p - v * sin_p
                y = u * sin_p + v * cos_p
            c = _point_slot_wall_clearance(x, y, minor, major)
            if c < best:
                best = c
    return best


def _swept_round_clearance(
    lead_radius: float,
    kin: _TwoBendKinematics,
    free_length: float,
    z_lo: float,
    z_hi: float,
    hole_shape: str,
    *,
    hole_diameter: float | None = None,
    slot_axes: tuple[float, float] | None = None,
    bend_slot_angle_deg: float | None = None,
) -> float | None:
    """Minimum wall clearance of a swept round lead in ``z in [z_lo, z_hi]``."""
    if hole_shape == "slot":
        assert slot_axes is not None and bend_slot_angle_deg is not None
        minor, major = sorted(slot_axes)
        cos_b, sin_b = _cos_sin_deg_float(bend_slot_angle_deg)
    else:
        assert hole_diameter is not None
        hole_radius = hole_diameter / 2.0

    def eval_rho(rho: float) -> float | None:
        bounds = _fiber_u_bounds(rho, kin, free_length, z_lo, z_hi)
        if bounds is None:
            return None
        v = math.sqrt(max(0.0, lead_radius * lead_radius - rho * rho))
        best = float("inf")
        for u in bounds:
            if hole_shape == "round":
                c = hole_radius - math.hypot(u, v)
                if c < best:
                    best = c
            else:
                for sv in (v, -v):
                    x = u * cos_b - sv * sin_b
                    y = u * sin_b + sv * cos_b
                    c = _point_slot_wall_clearance(x, y, minor, major)
                    if c < best:
                        best = c
        return best

    # Cosine-spaced samples in psi in [0, pi] cover rho in [-r, +r] densely near the poles.
    steps = 90
    psis = [math.pi * i / steps for i in range(steps + 1)]
    samples: list[tuple[float, int]] = []
    for idx, psi in enumerate(psis):
        val = eval_rho(-lead_radius * math.cos(psi))
        if val is not None:
            samples.append((val, idx))
    if not samples:
        return None
    best_val, best_idx = min(samples)
    lo = psis[max(0, best_idx - 1)]
    hi = psis[min(steps, best_idx + 1)]
    gr = (math.sqrt(5.0) - 1.0) / 2.0
    for _ in range(36):
        m1 = hi - gr * (hi - lo)
        m2 = lo + gr * (hi - lo)
        v1 = eval_rho(-lead_radius * math.cos(m1))
        v2 = eval_rho(-lead_radius * math.cos(m2))
        if v1 is None and v2 is None:
            break
        if v1 is not None and (v2 is None or v1 <= v2):
            hi = m2
            if v1 < best_val:
                best_val = v1
        else:
            assert v2 is not None
            lo = m1
            if v2 < best_val:
                best_val = v2
    return best_val


def _straight_shank_bore_sweep(
    profile: LeadProfile,
    hole: dict,
    *,
    bend_ends_at_z_mm: float | None,
    tolerance_mm: float | None,
    tolerance_source: str | None,
    tolerance_reason: str,
    slot_tolerance: FinishedSlotTolerance | None,
    slot_tolerance_reason: str,
) -> dict:
    """Swept-bore record when only the centered straight shank enters ``z > 0``."""
    if hole["shape"] == "slot":
        first, second = hole["size_mm"]
        axes = Decimal(str(first)), Decimal(str(second))
        nom_gap = _slot_wall_clearance(axes, profile)
        nom_status = "fail" if nom_gap < 0 else "pass"
        if slot_tolerance is None:
            tol: dict = {"status": "unassessed", "reason": slot_tolerance_reason}
        else:
            lower = Decimal(str(slot_tolerance.lower_mm))
            smallest = axes[0] + lower, axes[1] + lower
            if min(smallest) <= 0:
                tol = {
                    "status": "unassessed",
                    "reason": "finished slot tolerance leaves a nonpositive axis",
                }
            else:
                tol_gap = _slot_wall_clearance(smallest, profile)
                tol = {
                    "status": "fail" if tol_gap < 0 else "pass",
                    "source": slot_tolerance.source,
                    "tolerance_mm": slot_tolerance.lower_mm,
                    "minimum_size_mm": [float(d) for d in smallest],
                    "wall_clearance_mm": round(float(tol_gap), _LEAD_MARGIN_DECIMALS),
                }
    else:
        diameter = Decimal(str(hole["diameter_mm"]))
        required = profile.required_diameter_decimal_mm()
        nom_gap = (diameter - required) / Decimal(2)
        nom_status = "fail" if nom_gap < 0 else "pass"
        if tolerance_mm is None:
            tol = {"status": "unassessed", "reason": tolerance_reason}
        else:
            min_hole = diameter + Decimal(str(tolerance_mm))
            if min_hole <= 0:
                tol = {
                    "status": "unassessed",
                    "reason": "finished hole tolerance leaves a nonpositive diameter",
                }
            else:
                tol_gap = (min_hole - required) / Decimal(2)
                tol = {
                    "status": "fail" if tol_gap < 0 else "pass",
                    "source": tolerance_source,
                    "tolerance_mm": tolerance_mm,
                    "minimum_hole_mm": round(float(min_hole), _LEAD_MARGIN_DECIMALS),
                    "wall_clearance_mm": round(float(tol_gap), _LEAD_MARGIN_DECIMALS),
                }
    overall = "fail" if (nom_status == "fail" or tol["status"] == "fail") else "pass"
    return {
        "status": overall,
        "evidence_declared": True,
        "bend_ends_at_z_mm": bend_ends_at_z_mm,
        "curved_metal_in_bore": False,
        "nominal_wall_clearance_mm": round(float(nom_gap), _LEAD_MARGIN_DECIMALS),
        "nominal_status": nom_status,
        "tolerance": tol,
    }


def _assess_lead_reach_and_bore_sweep(
    profile: LeadProfile | None,
    hole: dict,
    *,
    transverse_status: str,
    transverse_reason: str | None,
    axial_error: str | None,
    board_thickness_mm: Decimal | None,
    board_thickness_source: str | None,
    board_thickness_reason: str | None,
    thickness_tolerance: FinishedBoardThicknessTolerance | None,
    thickness_tolerance_reason: str,
    tolerance_mm: float | None,
    tolerance_source: str | None,
    tolerance_reason: str,
    slot_tolerance: FinishedSlotTolerance | None,
    slot_tolerance_reason: str,
) -> tuple[dict, dict]:
    """Assess axial solder-side reach and swept-bore clearance independently of shank fit."""
    if profile is None:
        reason = axial_error or "no verified lead profile declared"
        unassessed = {
            "status": "unassessed",
            "evidence_declared": False,
            "missing": ["min_free_length_mm", "standoff_mm", "form"],
            "reason": reason,
        }
        return dict(unassessed), dict(unassessed)

    evidence_declared = (
        axial_error is not None
        or profile.min_free_length_mm is not None
        or profile.standoff_mm is not None
        or profile.form is not None
    )
    if not evidence_declared:
        unassessed = {
            "status": "unassessed",
            "evidence_declared": False,
            "missing": ["min_free_length_mm", "standoff_mm", "form"],
            "reason": (
                "no axial reach or lead-form evidence declared "
                "(missing min_free_length_mm, standoff_mm, form)"
            ),
        }
        return dict(unassessed), dict(unassessed)

    if axial_error is not None:
        err_record = {
            "status": "unassessed",
            "evidence_declared": True,
            "reason": axial_error,
        }
        return dict(err_record), dict(err_record)

    # --- Reach assessment ---
    missing_reach: list[str] = []
    reason_parts: list[str] = []
    if profile.min_free_length_mm is None:
        missing_reach.append("min_free_length_mm")
    if profile.standoff_mm is None:
        missing_reach.append("standoff_mm")
    if profile.form is None:
        missing_reach.append("form")
    if missing_reach:
        reason_parts.append(f"missing {', '.join(missing_reach)}")
    if board_thickness_mm is None:
        missing_reach.append("board_thickness_mm")
        reason_parts.append(board_thickness_reason or "no board thickness declared")

    kin: _TwoBendKinematics | None = None
    if missing_reach:
        reach: dict = {
            "status": "unassessed",
            "evidence_declared": True,
            "missing": missing_reach,
            "reason": "; ".join(reason_parts),
        }
    else:
        assert profile.min_free_length_mm is not None
        assert profile.standoff_mm is not None
        assert profile.form is not None
        assert board_thickness_mm is not None
        free_len = Decimal(str(profile.min_free_length_mm))
        standoff = Decimal(str(profile.standoff_mm))
        form = profile.form
        jog_complete = True
        required_jog_len: Decimal | None = None

        if form.kind == "straight":
            extra_dev = Decimal(0)
            z_tip = -standoff + free_len
        else:
            kin = _two_bend_kinematics(form, profile.standoff_mm)
            extra_dev = kin.extra_developed_length
            required_jog_len = kin.upper_straight + kin.ds_jog
            if free_len < required_jog_len:
                jog_complete = False
                _, z_tip, _, _ = _two_bend_tip_state(kin, free_len)
            else:
                z_tip = -standoff + free_len - extra_dev

        nom_proj = z_tip - board_thickness_mm
        nom_status = "fail" if (not jog_complete or nom_proj < 0) else "pass"
        if thickness_tolerance is None:
            reach_tol: dict = {
                "status": "unassessed",
                "reason": thickness_tolerance_reason,
            }
        else:
            upper = Decimal(str(thickness_tolerance.upper_mm))
            max_thickness = board_thickness_mm + upper
            tol_proj = z_tip - max_thickness
            tol_status = "fail" if (not jog_complete or tol_proj < 0) else "pass"
            reach_tol = {
                "status": tol_status,
                "source": thickness_tolerance.source,
                "upper_mm": thickness_tolerance.upper_mm,
                "max_board_thickness_mm": round(float(max_thickness), _LEAD_MARGIN_DECIMALS),
                "projection_mm": round(float(tol_proj), _LEAD_MARGIN_DECIMALS),
            }
        reach_status = "fail" if (nom_status == "fail" or reach_tol["status"] == "fail") else "pass"
        reach = {
            "status": reach_status,
            "evidence_declared": True,
            "min_free_length_mm": profile.min_free_length_mm,
            "standoff_mm": profile.standoff_mm,
            "board_thickness_mm": round(float(board_thickness_mm), _LEAD_MARGIN_DECIMALS),
            "board_thickness_source": board_thickness_source,
            "form": _lead_form_record(form),
            "extra_developed_length_mm": round(float(extra_dev), _LEAD_MARGIN_DECIMALS),
            "vertical_reach_below_front_copper_mm": round(float(z_tip), _LEAD_MARGIN_DECIMALS),
            "nominal_projection_mm": round(float(nom_proj), _LEAD_MARGIN_DECIMALS),
            "nominal_status": nom_status,
            "tolerance": reach_tol,
        }
        if not jog_complete and required_jog_len is not None:
            reach["jog_complete"] = False
            reach["required_jog_length_mm"] = round(float(required_jog_len), _LEAD_MARGIN_DECIMALS)
            reach["reason"] = (
                f"min_free_length_mm ({profile.min_free_length_mm:.3f} mm) is shorter than "
                f"the declared jog developed length ({float(required_jog_len):.3f} mm)"
            )

    # --- Swept-bore assessment ---
    if transverse_status == "unassessed":
        bore_sweep: dict = {
            "status": "unassessed",
            "evidence_declared": True,
            "reason": transverse_reason or "transverse hole geometry is unassessed",
        }
        return reach, bore_sweep

    if profile.form is None:
        bore_sweep = {
            "status": "unassessed",
            "evidence_declared": True,
            "missing": ["form"],
            "reason": "no lead-form profile declared (missing form)",
        }
        return reach, bore_sweep

    if profile.form.kind == "straight":
        bore_sweep = _straight_shank_bore_sweep(
            profile,
            hole,
            bend_ends_at_z_mm=None,
            tolerance_mm=tolerance_mm,
            tolerance_source=tolerance_source,
            tolerance_reason=tolerance_reason,
            slot_tolerance=slot_tolerance,
            slot_tolerance_reason=slot_tolerance_reason,
        )
        return reach, bore_sweep

    if missing_reach:
        bore_sweep = {
            "status": "unassessed",
            "evidence_declared": True,
            "missing": missing_reach,
            "reason": "; ".join(reason_parts),
        }
        return reach, bore_sweep

    assert profile.min_free_length_mm is not None
    assert profile.standoff_mm is not None
    assert board_thickness_mm is not None
    assert kin is not None
    form = profile.form
    z_bend2_end_rounded = round(float(kin.z_bend2_end), _LEAD_MARGIN_DECIMALS)

    if profile.shape == "round" and hole["shape"] == "slot" and form.bend_slot_angle_deg is None:
        bore_sweep = {
            "status": "unassessed",
            "evidence_declared": True,
            "bend_ends_at_z_mm": z_bend2_end_rounded,
            "curved_metal_in_bore": bool(kin.z_bend2_end > 0),
            "missing": ["form.bend_slot_angle_deg"],
            "reason": "formed round lead in a plated slot requires form.bend_slot_angle_deg",
        }
        return reach, bore_sweep

    if kin.z_bend2_end <= 0:
        bore_sweep = _straight_shank_bore_sweep(
            profile,
            hole,
            bend_ends_at_z_mm=z_bend2_end_rounded,
            tolerance_mm=tolerance_mm,
            tolerance_source=tolerance_source,
            tolerance_reason=tolerance_reason,
            slot_tolerance=slot_tolerance,
            slot_tolerance_reason=slot_tolerance_reason,
        )
        return reach, bore_sweep

    # Curved metal may enter z in [0, t_eval]; compute exact swept wall clearance.
    free_len = Decimal(str(profile.min_free_length_mm))
    t_nom_f = float(board_thickness_mm)
    t_tol_f = (
        float(board_thickness_mm + Decimal(str(thickness_tolerance.upper_mm)))
        if thickness_tolerance is not None
        else t_nom_f
    )

    def _compute_swept_clearance(
        z_hi: float,
        *,
        hole_diameter: float | None = None,
        slot_axes: tuple[float, float] | None = None,
    ) -> float | None:
        if profile.shape == "rectangular":
            assert profile.width_mm is not None and profile.thickness_mm is not None
            assert form.bend_plane is not None
            if form.bend_plane == "thickness":
                half_u = profile.thickness_mm / 2.0
                half_v = profile.width_mm / 2.0
            else:
                half_u = profile.width_mm / 2.0
                half_v = profile.thickness_mm / 2.0
            u_bounds = _rectangular_swept_u_bounds(half_u, kin, free_len, 0.0, z_hi)
            if u_bounds is None:
                return None
            return _swept_rectangular_clearance(
                u_bounds[0],
                u_bounds[1],
                half_v,
                hole["shape"],
                hole_diameter=hole_diameter,
                slot_axes=slot_axes,
                slot_angle_deg=profile.slot_angle_deg,
                bend_plane=form.bend_plane,
            )
        assert profile.diameter_mm is not None
        return _swept_round_clearance(
            profile.diameter_mm / 2.0,
            kin,
            float(free_len),
            0.0,
            z_hi,
            hole["shape"],
            hole_diameter=hole_diameter,
            slot_axes=slot_axes,
            bend_slot_angle_deg=form.bend_slot_angle_deg,
        )

    if hole["shape"] == "slot":
        first, second = hole["size_mm"]
        nom_axes = (float(first), float(second))
        nom_clear = _compute_swept_clearance(t_nom_f, slot_axes=nom_axes)
        if nom_clear is None:
            bore_sweep = {
                "status": "unassessed",
                "evidence_declared": True,
                "bend_ends_at_z_mm": z_bend2_end_rounded,
                "curved_metal_in_bore": False,
                "reason": "lead terminates above front copper and does not enter the bore",
            }
            return reach, bore_sweep
        nom_sweep_status = "fail" if nom_clear < 0 else "pass"
        if slot_tolerance is None:
            sweep_tol: dict = {"status": "unassessed", "reason": slot_tolerance_reason}
        else:
            lower = Decimal(str(slot_tolerance.lower_mm))
            smallest = (Decimal(str(first)) + lower, Decimal(str(second)) + lower)
            if min(smallest) <= 0:
                sweep_tol = {
                    "status": "unassessed",
                    "reason": "finished slot tolerance leaves a nonpositive axis",
                }
            else:
                tol_clear = _compute_swept_clearance(
                    t_tol_f, slot_axes=(float(smallest[0]), float(smallest[1]))
                )
                assert tol_clear is not None
                sweep_tol = {
                    "status": "fail" if tol_clear < 0 else "pass",
                    "source": slot_tolerance.source,
                    "tolerance_mm": slot_tolerance.lower_mm,
                    "minimum_size_mm": [float(d) for d in smallest],
                    "wall_clearance_mm": round(tol_clear, _LEAD_MARGIN_DECIMALS),
                }
    else:
        hole_dia = float(hole["diameter_mm"])
        nom_clear = _compute_swept_clearance(t_nom_f, hole_diameter=hole_dia)
        if nom_clear is None:
            bore_sweep = {
                "status": "unassessed",
                "evidence_declared": True,
                "bend_ends_at_z_mm": z_bend2_end_rounded,
                "curved_metal_in_bore": False,
                "reason": "lead terminates above front copper and does not enter the bore",
            }
            return reach, bore_sweep
        nom_sweep_status = "fail" if nom_clear < 0 else "pass"
        if tolerance_mm is None:
            sweep_tol = {"status": "unassessed", "reason": tolerance_reason}
        else:
            min_hole = Decimal(str(hole_dia)) + Decimal(str(tolerance_mm))
            if min_hole <= 0:
                sweep_tol = {
                    "status": "unassessed",
                    "reason": "finished hole tolerance leaves a nonpositive diameter",
                }
            else:
                tol_clear = _compute_swept_clearance(t_tol_f, hole_diameter=float(min_hole))
                assert tol_clear is not None
                sweep_tol = {
                    "status": "fail" if tol_clear < 0 else "pass",
                    "source": tolerance_source,
                    "tolerance_mm": tolerance_mm,
                    "minimum_hole_mm": round(float(min_hole), _LEAD_MARGIN_DECIMALS),
                    "wall_clearance_mm": round(tol_clear, _LEAD_MARGIN_DECIMALS),
                }

    sweep_status = (
        "fail" if (nom_sweep_status == "fail" or sweep_tol["status"] == "fail") else "pass"
    )
    bore_sweep = {
        "status": sweep_status,
        "evidence_declared": True,
        "bend_ends_at_z_mm": z_bend2_end_rounded,
        "curved_metal_in_bore": True,
        "nominal_wall_clearance_mm": round(nom_clear, _LEAD_MARGIN_DECIMALS),
        "nominal_status": nom_sweep_status,
        "tolerance": sweep_tol,
    }
    return reach, bore_sweep


def _wire_record(wire: WireTermination) -> dict:
    """Serialized form of a declared wire termination (prepared diameter + source)."""
    return {"diameter_mm": wire.diameter_mm, "source": wire.source}


def _no_lead_record(no_lead: NoLeadPad) -> dict:
    """Serialized form of a declared no-lead pad (source only, Issue #10812)."""
    return {"source": no_lead.source}


def _slot_wall_clearance(size: tuple[Decimal, Decimal], profile: LeadProfile) -> Decimal:
    """Minimum signed distance from the centred lead to a capsule wall."""
    minor, major = sorted(size)
    radius = minor / 2
    if profile.shape == "round":
        return radius - profile.required_diameter_decimal_mm() / 2
    width, thickness = (Decimal(str(n)) / 2 for n in profile.max_dimensions_mm())
    angle = profile.slot_angle_deg
    assert angle is not None
    # Avoid trigonometric roundoff for tangent leads on the coordinate axes.
    if angle in (0, 180):
        cosine, sine = Decimal(1), Decimal(0)
    elif angle == 90:
        cosine, sine = Decimal(0), Decimal(1)
    else:
        radians = math.radians(angle)
        cosine, sine = Decimal(str(math.cos(radians))), Decimal(str(math.sin(radians)))
    # Central symmetry leaves two distinct rectangle corners. The farthest
    # corner from the capsule centreline determines the clearance.
    half_segment = (major - minor) / 2
    farthest_squared = Decimal(0)
    for y in (thickness, -thickness):
        x_rot = width * cosine - y * sine
        y_rot = width * sine + y * cosine
        cap_dx = max(Decimal(0), abs(x_rot) - half_segment)
        farthest_squared = max(farthest_squared, cap_dx**2 + y_rot**2)
    return radius - farthest_squared.sqrt()


def _slot_lead_fit(
    record: dict, profile: LeadProfile, tolerance: FinishedSlotTolerance | None, reason: str
) -> dict:
    first, second = record["hole"]["size_mm"]
    axes = Decimal(str(first)), Decimal(str(second))
    gap = _slot_wall_clearance(axes, profile)
    nominal = "fail" if gap < 0 else "pass"
    result = {
        **record,
        "nominal_wall_clearance_mm": round(float(gap), 3),
        "nominal_status": nominal,
        "status": nominal,
    }
    if tolerance is None:
        result["tolerance"] = {"status": "unassessed", "reason": reason}
        return result
    lower = Decimal(str(tolerance.lower_mm))
    smallest = axes[0] + lower, axes[1] + lower
    if min(smallest) <= 0:
        result["tolerance"] = {
            "status": "unassessed",
            "reason": "finished slot tolerance leaves a nonpositive axis",
        }
        return result
    wall = _slot_wall_clearance(smallest, profile)
    status = "fail" if wall < 0 else "pass"
    result["tolerance"] = {
        "status": status,
        "source": tolerance.source,
        "tolerance_mm": tolerance.lower_mm,
        "minimum_size_mm": [float(d) for d in smallest],
        "wall_clearance_mm": round(float(wall), 3),
    }
    if status == "fail":
        result["status"] = "fail"
    return result


def _lead_fit_finding(
    reference: str,
    pad: Pad,
    entry: BOMEntry | None,
    profile: LeadProfile | None,
    tolerance_mm: float | None,
    tolerance_source: str | None,
    tolerance_reason: str,
    profile_error: str | None,
    wire: WireTermination | None = None,
    slot_tolerance: FinishedSlotTolerance | None = None,
    slot_tolerance_reason: str = "no finished plated-slot tolerance declared",
    no_lead: NoLeadPad | None = None,
    axial_error: str | None = None,
    board_thickness_mm: Decimal | None = None,
    board_thickness_source: str | None = None,
    board_thickness_reason: str | None = None,
    thickness_tolerance: FinishedBoardThicknessTolerance | None = None,
    thickness_tolerance_reason: str = "no finished board-thickness tolerance declared",
) -> dict:
    """Build one per-pad lead-fit record (Issue #10299, #11491).

    The drill geometry is read independently of the copper pad outline:
    ``pad.drill`` is the round finished-hole diameter and
    ``pad.drill_size`` holds both slot axes.  A negative nominal margin
    fails nominal fit; a negative margin at minimum finish fails fit at
    tolerance even when the nominal margin is positive.  Margins are
    computed at full precision (required diameter subtracted from the
    opening diameter) and rounded for reporting; the verdicts use the
    unrounded values.

    A declared wire termination (Issue #10473) is assessed the same way
    from the maximum outside diameter of its prepared end: *profile* is
    the round profile built from the declaration, ``mpn`` stays unset
    because no part describes the pad, and the declaration is carried in
    ``wire`` instead of ``lead``.

    A declared no-lead pad (Issue #10812) reports ``status: "no_lead"``
    with its auditable ``source`` and is never folded into ``unassessed``.

    Component-lead pads also carry ``transverse_status``, ``reach``, and
    ``bore_sweep`` (Issue #11491) so transverse shank fit is reported
    independently of axial solder-side reach and swept-bore slot entry.
    """
    mpn = entry.part if entry is not None else None
    lead_record = _lead_record(profile) if profile is not None and wire is None else None
    wire_record = _wire_record(wire) if wire is not None else None
    no_lead_record = _no_lead_record(no_lead) if no_lead is not None else None

    if pad.drill_size is not None:
        slot_w, slot_h = pad.drill_size
        hole: dict = {"shape": "slot", "size_mm": [slot_w, slot_h]}
    else:
        hole_mm = float(pad.drill)
        hole = {"shape": "round", "diameter_mm": hole_mm}

    if no_lead is not None:
        return {
            "reference": reference,
            "pad": pad.number,
            "mpn": mpn,
            "hole": hole,
            "lead": None,
            "wire": None,
            "no_lead": no_lead_record,
            "status": "no_lead",
            "reason": f"no inserted lead declared: {no_lead.source}",
        }

    def _finalize_component_pad(finding: dict) -> dict:
        if wire is not None:
            return finding
        transverse_status = finding["status"]
        reach, bore_sweep = _assess_lead_reach_and_bore_sweep(
            profile,
            hole,
            transverse_status=transverse_status,
            transverse_reason=finding.get("reason"),
            axial_error=axial_error,
            board_thickness_mm=board_thickness_mm,
            board_thickness_source=board_thickness_source,
            board_thickness_reason=board_thickness_reason,
            thickness_tolerance=thickness_tolerance,
            thickness_tolerance_reason=thickness_tolerance_reason,
            tolerance_mm=tolerance_mm,
            tolerance_source=tolerance_source,
            tolerance_reason=tolerance_reason,
            slot_tolerance=slot_tolerance,
            slot_tolerance_reason=slot_tolerance_reason,
        )
        overall_status = (
            "fail"
            if (
                transverse_status == "fail"
                or reach["status"] == "fail"
                or bore_sweep["status"] == "fail"
            )
            else transverse_status
        )
        return {
            **finding,
            "transverse_status": transverse_status,
            "reach": reach,
            "bore_sweep": bore_sweep,
            "status": overall_status,
        }

    if pad.drill_size is not None:
        x, y = pad.drill_size
        record = {
            "reference": reference,
            "pad": pad.number,
            "mpn": mpn,
            "hole": hole,
            "lead": lead_record,
            "wire": wire_record,
            "no_lead": None,
        }
        if min(x, y) <= 0:
            reason = "invalid slot dimensions"
        elif profile is None:
            reason = profile_error or "no verified lead or prepared-wire dimensions"
        elif profile.shape == "rectangular" and profile.slot_angle_deg is None:
            reason = "rectangular lead orientation to the slot long axis is unknown"
        else:
            return _finalize_component_pad(
                _slot_lead_fit(record, profile, slot_tolerance, slot_tolerance_reason)
            )
        return _finalize_component_pad(
            {
                **record,
                "status": "unassessed",
                "reason": f"slot hole {x:.3f} x {y:.3f} mm: {reason}",
            }
        )

    if hole_mm <= 0:
        return _finalize_component_pad(
            {
                "reference": reference,
                "pad": pad.number,
                "mpn": mpn,
                "hole": hole,
                "lead": lead_record,
                "wire": wire_record,
                "no_lead": None,
                "status": "unassessed",
                "reason": "through-hole pad has no drill diameter",
            }
        )

    if profile is None:
        if profile_error:
            reason = profile_error
        elif wire is not None:
            reason = (
                f"wire termination declared for pad {pad.number} of {reference} "
                "without a prepared diameter"
            )
        elif entry is None:
            reason = (
                f"no verified lead dimensions: reference {reference} has no "
                "bom_entries assignment in the project spec"
            )
        else:
            reason = f"no verified lead dimensions declared for pad {pad.number} of {mpn}"
        return _finalize_component_pad(
            {
                "reference": reference,
                "pad": pad.number,
                "mpn": mpn,
                "hole": hole,
                "lead": None,
                "wire": wire_record,
                "no_lead": None,
                "status": "unassessed",
                "reason": reason,
            }
        )

    # Preserve decimal fabrication dimensions through the tolerance addition.
    diameter = Decimal(str(hole_mm))
    required_mm = profile.required_diameter_decimal_mm()
    nominal_margin = diameter - required_mm
    finding: dict = {
        "reference": reference,
        "pad": pad.number,
        "mpn": mpn,
        "hole": hole,
        "lead": lead_record,
        "wire": wire_record,
        "no_lead": None,
        "required_diameter_mm": round(float(required_mm), _LEAD_MARGIN_DECIMALS),
        "nominal_margin_mm": round(float(nominal_margin), _LEAD_MARGIN_DECIMALS),
        "nominal_status": "fail" if nominal_margin < 0 else "pass",
    }

    if tolerance_mm is None:
        # Valid lead data, unknown hole tolerance: report the nominal fit
        # and mark the tolerance result unassessed.
        finding["tolerance"] = {
            "status": "unassessed",
            "reason": tolerance_reason,
        }
        finding["status"] = "fail" if nominal_margin < 0 else "pass"
        return _finalize_component_pad(finding)

    minimum_hole_mm = diameter + Decimal(str(tolerance_mm))
    minimum_margin = minimum_hole_mm - required_mm
    finding["tolerance"] = {
        "status": "fail" if minimum_margin < 0 else "pass",
        "tolerance_mm": tolerance_mm,
        "source": tolerance_source,
        "minimum_hole_mm": round(float(minimum_hole_mm), _LEAD_MARGIN_DECIMALS),
        "minimum_margin_mm": round(float(minimum_margin), _LEAD_MARGIN_DECIMALS),
    }
    finding["status"] = "fail" if (nominal_margin < 0 or minimum_margin < 0) else "pass"
    return _finalize_component_pad(finding)


def _format_lead_finding(f: dict) -> str:
    """One ``details`` line per pad, carrying the full per-pad evidence."""
    mpn = f.get("mpn")
    tag = f"{f['reference']} pad {f['pad']}" + (f" [{mpn}]" if mpn else "")

    if f["status"] == "no_lead":
        return f"{tag}: {f['reason']}"

    transverse_status = f.get("transverse_status", f["status"])
    if transverse_status == "unassessed":
        base = f"{tag}: unassessed: {f['reason']}"
    else:
        hole = f["hole"]
        hole_desc = (
            f"hole {hole['diameter_mm']:.{_LEAD_MARGIN_DECIMALS}f} mm round"
            if hole["shape"] == "round"
            else (
                f"slot {hole['size_mm'][0]:.{_LEAD_MARGIN_DECIMALS}f} x "
                f"{hole['size_mm'][1]:.{_LEAD_MARGIN_DECIMALS}f} mm"
            )
        )
        wire = f.get("wire")
        lead = f["lead"] or {}
        if wire is not None:
            lead_desc = f"wire termination dia {wire['diameter_mm']:.{_LEAD_MARGIN_DECIMALS}f} mm"
            source = wire.get("source")
        elif lead.get("shape") == "round":
            lead_desc = f"round lead dia {lead['diameter_mm']:.{_LEAD_MARGIN_DECIMALS}f} mm"
            source = lead.get("source")
        else:
            lead_desc = (
                f"rectangular lead {lead['width_mm']:.{_LEAD_MARGIN_DECIMALS}f} x "
                f"{lead['thickness_mm']:.{_LEAD_MARGIN_DECIMALS}f} mm"
            )
            source = lead.get("source")
        src = f" per '{source}'" if source else ""
        if hole["shape"] == "slot":
            angle = (
                f" at {lead['slot_angle_deg']:g} deg to long axis"
                if "slot_angle_deg" in lead
                else ""
            )
            text = f"{tag}: {hole_desc} vs {lead_desc}{angle}{src}; nominal wall clearance {f['nominal_wall_clearance_mm']:+.3f} mm ({f['nominal_status']})"
            tol = f["tolerance"]
            if tol["status"] == "unassessed":
                base = f"{text}; tolerance unassessed: {tol['reason']}"
            else:
                x, y = tol["minimum_size_mm"]
                base = f"{text}; minimum slot {x:.3f} x {y:.3f} mm per '{tol['source']}', wall clearance {tol['wall_clearance_mm']:+.3f} mm ({tol['status']})"
        else:
            head = (
                f"{tag}: {hole_desc} vs {lead_desc} "
                f"(needs {f['required_diameter_mm']:.{_LEAD_MARGIN_DECIMALS}f} mm dia){src}"
            )
            margin_fmt = f".{_LEAD_MARGIN_DECIMALS}f"
            seg = (
                f"nominal margin {f['nominal_margin_mm']:+{margin_fmt}} mm ({f['nominal_status']})"
            )
            tol = f["tolerance"]
            if tol["status"] == "unassessed":
                seg += f"; tolerance unassessed: {tol['reason']}"
            else:
                seg += (
                    f"; tolerance {tol['tolerance_mm']:+{margin_fmt}} mm"
                    + (f" per '{tol['source']}'" if tol.get("source") else "")
                    + f" -> min hole {tol['minimum_hole_mm']:{margin_fmt}} mm, "
                    f"min margin {tol['minimum_margin_mm']:+{margin_fmt}} mm ({tol['status']})"
                )
            base = f"{head}; {seg}"

    extras: list[str] = []
    reach = f.get("reach")
    if isinstance(reach, dict) and reach.get("evidence_declared"):
        if reach["status"] == "unassessed":
            extras.append(f"reach unassessed: {reach['reason']}")
        else:
            r_text = (
                f"reach projection {reach['nominal_projection_mm']:+.3f} mm on "
                f"{reach['board_thickness_mm']:.3f} mm board "
                f"({reach['board_thickness_source']}, {reach['nominal_status']})"
            )
            if reach.get("jog_complete") is False:
                r_text += f" [{reach['reason']}]"
            rtol = reach["tolerance"]
            if rtol["status"] == "unassessed":
                r_text += f", max-thickness unassessed: {rtol['reason']}"
            else:
                r_text += (
                    f", max-thickness {rtol['max_board_thickness_mm']:.3f} mm "
                    f"per '{rtol['source']}' projection {rtol['projection_mm']:+.3f} mm "
                    f"({rtol['status']})"
                )
            extras.append(r_text)

    sweep = f.get("bore_sweep")
    if isinstance(sweep, dict) and sweep.get("evidence_declared"):
        if sweep["status"] == "unassessed":
            extras.append(f"bore sweep unassessed: {sweep['reason']}")
        else:
            if sweep["curved_metal_in_bore"]:
                curved_note = (
                    f"curved metal in bore (bend ends z={sweep['bend_ends_at_z_mm']:+.3f} mm)"
                )
            else:
                curved_note = "straight shank in bore"
            s_text = (
                f"bore sweep {curved_note}, nominal wall clearance "
                f"{sweep['nominal_wall_clearance_mm']:+.3f} mm ({sweep['nominal_status']})"
            )
            stol = sweep["tolerance"]
            if stol["status"] == "unassessed":
                s_text += f", min-hole unassessed: {stol['reason']}"
            else:
                s_text += f", min-hole wall clearance {stol['wall_clearance_mm']:+.3f} mm ({stol['status']})"
            extras.append(s_text)

    if extras:
        return f"{base}; " + "; ".join(extras)
    return base


def _lead_finding_sort_key(f: dict) -> tuple[int, tuple, tuple[int, int, str]]:
    """Failures first, then unassessed, then passes, then no-lead; ref/pad order within."""
    order = {"fail": 0, "unassessed": 1, "pass": 2, "no_lead": 3}
    pad_no = str(f["pad"])
    pad_key: tuple[int, int, str] = (0, int(pad_no), "") if pad_no.isdigit() else (1, 0, pad_no)
    return (order.get(f["status"], 4), _ref_sort_key(f["reference"]), pad_key)


_NO_TOLERANCE_REASON = "no finished-hole tolerance declared in requirements.manufacturing"
_NO_UPPER_TOLERANCE_REASON = (
    "no upper finished-hole tolerance declared in requirements.manufacturing"
)
_PLATED_HOLE_TYPES = ("thru_hole", "through_hole")


@dataclass(frozen=True)
class _FinishedHoleOrder:
    """Finished-hole evidence of the spec's fab order for one export.

    ``fab_mismatch`` is set when the spec's order was placed with another
    fabricator than this export's, which leaves none of it applicable.
    """

    lower_mm: float | None
    upper_mm: float | None
    source: str | None
    fab_mismatch: str | None
    guarantees: tuple[FinishedHoleGuarantee, ...]
    pitch_tolerance: float | None = None
    pitch_source: str | None = None
    pitch_scope_error: str | None = None
    slot_tolerance: FinishedSlotTolerance | None = None
    thickness_tolerance: FinishedBoardThicknessTolerance | None = None
    position: HolePositionTolerance | None = None
    position_scope_error: str | None = None

    @property
    def applicable(self) -> bool:
        return self.fab_mismatch is None

    @property
    def reason(self) -> str:
        return self.fab_mismatch or _NO_TOLERANCE_REASON


def _decimal_mm(value: float) -> Decimal:
    """A declared millimetre value as an exact decimal, kept clear of binary rounding."""
    return Decimal(str(value))


def _limit_result(value: Decimal, low: Decimal, high: Decimal) -> dict:
    """Compare one dimension with inclusive drawing limits and report the excess in mm."""
    if value < low:
        return {
            "status": "fail",
            "side": "lower",
            "overrun_mm": float(low - value),
        }
    if value > high:
        return {
            "status": "fail",
            "side": "upper",
            "overrun_mm": float(value - high),
        }
    return {"status": "pass"}


def _combined_status(results: Iterable[dict]) -> str:
    """The worst of several independently judged measurements."""
    statuses = {result["status"] for result in results}
    return next((status for status in ("fail", "unassessed") if status in statuses), "pass")


def _round_hole_mm(pad: Pad) -> float | None:
    """Diameter of a pad's plated round hole, or ``None`` for a slot or no drill."""
    if pad.drill_size is not None:
        return None
    hole_mm = float(pad.drill)
    return hole_mm if math.isfinite(hole_mm) and hole_mm > 0 else None


def _declared_pads(footprint: Footprint, number: str) -> tuple[list[Pad], str | None]:
    """The plated through-hole pads a declared pad number names, or why it names none."""
    matching = [
        pad for pad in footprint.pads if pad.number == number and pad.type in _PLATED_HOLE_TYPES
    ]
    if matching:
        return matching, None
    if any(pad.number == number for pad in footprint.pads):
        return (
            [],
            f"declared pad {number} on {footprint.reference} is not a plated through-hole pad",
        )
    return [], f"declared pad {number} not found on {footprint.reference}"


def _drawing_record(declaration: MountingHoleDeclaration, limits: DimensionLimits) -> dict:
    """Serialized form of a drawing's inclusive limits and their source."""
    return {"source": declaration.source, "min_mm": limits.min_mm, "max_mm": limits.max_mm}


def _mounting_hole_finding(
    reference: str,
    pad: Pad,
    mpn: str,
    declaration: MountingHoleDeclaration,
    order: _FinishedHoleOrder,
    guarantee: FinishedHoleGuarantee | None,
    spec_errors: AssemblySpecErrors,
) -> dict:
    """Build one per-hole mounting record (Issue #10476).

    The nominal drill and each evidenced end of the finished-hole interval
    are judged independently against the drawing's inclusive limits, so a
    nominal mismatch is told apart from a hole that is nominally correct
    but whose order tolerance exceeds a limit.  A missing order bound
    leaves that end unassessed and never passes it.
    """
    limits = declaration.hole_diameter
    drawing = _drawing_record(declaration, limits)
    finding: dict = {"reference": reference, "pad": pad.number, "mpn": mpn}
    if pad.drill_size is not None:
        slot_w, slot_h = pad.drill_size
        finding.update(
            hole={"shape": "slot", "size_mm": [slot_w, slot_h]},
            drawing=drawing,
            status="unassessed",
            reason=(
                f"slot hole {slot_w:.{_LEAD_MARGIN_DECIMALS}f} x "
                f"{slot_h:.{_LEAD_MARGIN_DECIMALS}f} mm; only round holes are assessed"
            ),
        )
        return finding

    hole_mm = _round_hole_mm(pad)
    if hole_mm is None:
        finding.update(
            hole={"shape": "round", "diameter_mm": float(pad.drill)},
            drawing=drawing,
            status="unassessed",
            reason="through-hole pad has no drill diameter",
        )
        return finding

    nominal_mm = _decimal_mm(hole_mm)
    low, high = _decimal_mm(limits.min_mm), _decimal_mm(limits.max_mm)
    nominal = _limit_result(nominal_mm, low, high)
    if guarantee is not None:
        order_result: dict = {
            "kind": "guarantee",
            "source": guarantee.source,
            "min_mm": guarantee.min_mm,
            "max_mm": guarantee.max_mm,
            "min": _limit_result(_decimal_mm(guarantee.min_mm), low, high),
            "max": _limit_result(_decimal_mm(guarantee.max_mm), low, high),
        }
    elif not order.applicable:
        order_result = {"status": "unassessed", "reason": order.reason}
    else:
        order_result = {"kind": "general", "source": order.source}
        ends = {
            "min": (order.lower_mm, spec_errors.tolerance or order.reason),
            "max": (
                order.upper_mm,
                spec_errors.tolerance_upper or spec_errors.tolerance or _NO_UPPER_TOLERANCE_REASON,
            ),
        }
        for end, (tolerance_mm, reason) in ends.items():
            if tolerance_mm is None:
                order_result[end] = {"status": "unassessed", "reason": reason}
            else:
                end_mm = nominal_mm + _decimal_mm(tolerance_mm)
                order_result[f"{end}_mm"] = float(end_mm)
                order_result[end] = _limit_result(end_mm, low, high)
    if "min" in order_result:
        order_result["status"] = _combined_status(order_result[end] for end in ("min", "max"))
    finding.update(
        hole={"shape": "round", "diameter_mm": hole_mm},
        drawing=drawing,
        nominal=nominal,
        order=order_result,
        status=_combined_status((nominal, order_result)),
    )
    return finding


def _pitch_member_issue(number: str, found: list[Pad], missing_reason: str | None) -> str | None:
    """Why a declared pad cannot serve as one end of the measured pitch."""
    if not found:
        return missing_reason
    if len(found) > 1:
        return f"declared pad {number} matches {len(found)} pads; the pair is ambiguous"
    pad = found[0]
    if pad.drill_size is not None:
        slot_w, slot_h = pad.drill_size
        return (
            f"declared pad {number} is a slot hole {slot_w:.{_LEAD_MARGIN_DECIMALS}f} x "
            f"{slot_h:.{_LEAD_MARGIN_DECIMALS}f} mm; only round holes are measured"
        )
    if _round_hole_mm(pad) is None:
        return f"declared pad {number} has no drill diameter"
    if pad.drill_offset != (0.0, 0.0):
        return f"declared pad {number} has an offset drill; its hole centre is not measured"
    return None


def _lead_pair_margin(
    diametral_gaps: list[Decimal], hole_pitch: Decimal, delta: Decimal, limits: DimensionLimits
) -> dict:
    # Each lead centre can translate by half of its diametral gap. The component
    # can turn freely, so only the distance between centres constrains the pair.
    low = max(Decimal(0), hole_pitch - delta)
    high = hole_pitch + delta
    return _lead_fit_interval(diametral_gaps, low, high, limits)


def _lead_fit_interval(
    diametral_gaps: list[Decimal], low: Decimal, high: Decimal, limits: DimensionLimits
) -> dict:
    mismatch = max(high - _decimal_mm(limits.min_mm), _decimal_mm(limits.max_mm) - low)
    margin = sum(diametral_gaps, Decimal(0)) / 2 - mismatch
    return {
        "status": "pass" if min(*diametral_gaps, margin) >= 0 else "fail",
        "individual_margins_mm": [float(gap) for gap in diametral_gaps],
        "hole_pitch_interval_mm": [float(low), float(high)],
        "pitch_margin_mm": float(margin),
    }


def _hole_position_interval(
    dx: Decimal, dy: Decimal, rotation: float, bound: HolePositionTolerance
) -> tuple[Decimal, Decimal]:
    """Attainable distances when two hole centres can move independently."""
    shift = 2 * _decimal_mm(bound.maximum_mm)
    if bound.geometry == "radial":
        pitch = (dx**2 + dy**2).sqrt()
        return max(Decimal(0), pitch - shift), pitch + shift

    # The positional tolerance is specified on board axes. Parsed pad positions
    # already contain the mirror of a back-side footprint, before its rotation.
    from ..core.geometry import rotate_pad_offset

    ax, ay = abs(dx), abs(dy)
    if rotation % 90:
        x, y = rotate_pad_offset(float(dx), float(dy), rotation)
        ax, ay = _decimal_mm(abs(x)), _decimal_mm(abs(y))
    near_x, near_y = max(Decimal(0), ax - shift), max(Decimal(0), ay - shift)
    return (near_x**2 + near_y**2).sqrt(), ((ax + shift) ** 2 + (ay + shift) ** 2).sqrt()


def _straight_lead_pair(
    fp: Footprint,
    declaration: StraightLeadPitch,
    mpn: str,
    per_pad: dict,
    order: _FinishedHoleOrder,
    errors: AssemblySpecErrors,
) -> dict:
    finding: dict = {
        "reference": fp.reference,
        "pads": list(declaration.pads),
        "mpn": mpn,
        "drawing": {**declaration.pitch.model_dump(), "source": declaration.source},
        "status": "unassessed",
    }
    gaps = []
    centers = []
    for number in declaration.pads:
        found, missing = _declared_pads(fp, number)
        reason = _pitch_member_issue(number, found, missing)
        if reason:
            return {**finding, "reason": reason}
        pad = found[0]
        record = per_pad[fp.reference, number]
        lead = record.get("lead") or {}
        if lead.get("shape") != "round":
            return {**finding, "reason": f"pad {number} needs a verified round component lead"}
        gaps.append(_decimal_mm(pad.drill) - _decimal_mm(lead["diameter_mm"]))
        centers.append(tuple(_decimal_mm(c) for c in pad.position))
    (x1, y1), (x2, y2) = centers
    pitch = ((x1 - x2) ** 2 + (y1 - y2) ** 2).sqrt()
    nominal = _lead_pair_margin(gaps, pitch, Decimal(0), declaration.pitch)
    finding["nominal"] = nominal
    finding["finished_hole_source"] = order.source
    finding["finished_pitch_source"] = order.pitch_source
    missing = (
        order.fab_mismatch or errors.tolerance or errors.pitch_tolerance or order.pitch_scope_error
    )
    if order.lower_mm is None or order.pitch_tolerance is None or missing:
        fabricated = {
            "status": "unassessed",
            "reason": missing or "finished hole diameter and pitch tolerances are both required",
        }
    else:
        fabricated = _lead_pair_margin(
            [g + _decimal_mm(order.lower_mm) for g in gaps],
            pitch,
            _decimal_mm(order.pitch_tolerance),
            declaration.pitch,
        )
    finding["fabricated"] = fabricated
    if order.pitch_tolerance is None and (order.position is not None or errors.hole_position):
        position = order.position
        reason = (
            errors.hole_position
            or order.fab_mismatch
            or order.position_scope_error
            or errors.tolerance
        )
        if position is None or reason or order.lower_mm is None:
            screen = {
                "status": "unassessed",
                "reason": reason or "minimum finished diameter is required",
            }
        else:
            low, high = _hole_position_interval(x2 - x1, y2 - y1, fp.rotation, position)
            screen = _lead_fit_interval(
                [gap + _decimal_mm(order.lower_mm) for gap in gaps], low, high, declaration.pitch
            )
        finding["position_model"] = {**screen, "bound": position.model_dump() if position else None}
    # A smaller hole can already fail at nominal centres when the order pitch
    # is unknown. Report that evidence independently of the full tolerance case.
    assessed = [nominal, fabricated]
    if order.lower_mm is not None:
        at_nominal_pitch = _lead_pair_margin(
            [g + _decimal_mm(order.lower_mm) for g in gaps], pitch, Decimal(0), declaration.pitch
        )
        finding["minimum_holes_at_nominal_pitch"] = at_nominal_pitch
        assessed.append(at_nominal_pitch)
    if order.pitch_tolerance is not None and order.lower_mm is None:
        at_nominal_diameter = _lead_pair_margin(
            gaps, pitch, _decimal_mm(order.pitch_tolerance), declaration.pitch
        )
        finding["nominal_holes_at_finished_pitch"] = at_nominal_diameter
        assessed.append(at_nominal_diameter)
    if finding.get("position_model", {}).get("status") == "fail":
        assessed.append(finding["position_model"])
    finding["status"] = _combined_status(assessed)
    return finding


def _mounting_pitch_finding(
    footprint: Footprint,
    mpn: str,
    declaration: MountingHoleDeclaration,
    limits: DimensionLimits,
    located: dict[str, tuple[list[Pad], str | None]],
    order: _FinishedHoleOrder,
    invalid_tolerance: str | None,
) -> dict:
    """Compare the distance between footprint-local hole centres with the drawing limits."""
    finding: dict = {
        "reference": footprint.reference,
        "pads": list(declaration.pads),
        "mpn": mpn,
        "drawing": _drawing_record(declaration, limits),
    }
    offsets: list[tuple[Decimal, Decimal]] = []
    for number in declaration.pads:
        found, missing_reason = located[number]
        issue = _pitch_member_issue(number, found, missing_reason)
        if issue is not None:
            finding.update(
                status="unassessed",
                reason=issue,
                fabricated={"status": "unassessed", "reason": issue},
            )
            return finding
        # Both pads belong to one footprint, so rotation leaves their distance
        # unchanged: the footprint-local coordinates give it exactly.
        offsets.append((_decimal_mm(found[0].position[0]), _decimal_mm(found[0].position[1])))
    (x1, y1), (x2, y2) = offsets
    distance_sq = (x1 - x2) ** 2 + (y1 - y2) ** 2
    low, high = _decimal_mm(limits.min_mm), _decimal_mm(limits.max_mm)
    # Judge squared distances against squared limits so no rounding of the
    # measured distance can hide an overrun.
    measured = distance_sq.sqrt()
    if distance_sq < low**2:
        nominal = {
            "status": "fail",
            "side": "lower",
            "overrun_mm": float(low - measured),
        }
    elif distance_sq > high**2:
        nominal = {
            "status": "fail",
            "side": "upper",
            "overrun_mm": float(measured - high),
        }
    else:
        nominal = {"status": "pass"}
    finding.update(measured_mm=float(measured), nominal=nominal, status=nominal["status"])
    reason = invalid_tolerance or order.pitch_scope_error
    tolerance = order.pitch_tolerance
    if tolerance is None or reason:
        finding["fabricated"] = {
            "status": "unassessed",
            "reason": reason or "no finished hole-to-hole pitch tolerance declared",
        }
        finding["status"] = _combined_status((nominal, finding["fabricated"]))
        return finding

    delta = _decimal_mm(tolerance)
    lower, upper = max(Decimal(0), measured - delta), measured + delta
    minimum, maximum = _limit_result(lower, low, high), _limit_result(upper, low, high)
    finding["fabricated"] = {
        "status": _combined_status((minimum, maximum)),
        "basis": "artwork_only",
        "source": order.pitch_source,
        "plus_minus_mm": tolerance,
        "min_mm": float(lower),
        "max_mm": float(upper),
        "min": minimum,
        "max": maximum,
    }
    finding["status"] = _combined_status((nominal, finding["fabricated"]))
    return finding


def _mounting_where(f: dict) -> str:
    """``C1 pad 1`` or ``C1 pads 1-2``."""
    if "pads" in f:
        return f"{f['reference']} pads {f['pads'][0]}-{f['pads'][1]}"
    return f"{f['reference']} pad {f['pad']}"


def _mounting_tag(f: dict) -> str:
    """A measurement's location with its MPN."""
    mpn = f.get("mpn")
    return _mounting_where(f) + (f" [{mpn}]" if mpn else "")


def _format_limit_result(result: dict) -> str:
    """``pass``, or which drawing limit is crossed, which way, and by how much."""
    if result["status"] != "fail":
        return "pass"
    verb, bound = ("exceeds", "max") if result["side"] == "upper" else ("undercuts", "min")
    amount = result["overrun_mm"]
    if amount < 10**-_LEAD_MARGIN_DECIMALS:
        display = f"{amount:.3g}"
    else:
        display = f"{amount:.{_LEAD_MARGIN_DECIMALS}f}"
    return f"{verb} drawing {bound} by {display} mm (fail)"


def _format_mounting_finding(f: dict) -> str:
    """One ``details`` line per hole or pair, carrying its full evidence."""
    tag = _mounting_tag(f)
    if "reason" in f:
        return f"{tag}: unassessed: {f['reason']}"

    drawing = f["drawing"]
    per_drawing = f" per '{drawing['source']}'"
    fmt = f".{_LEAD_MARGIN_DECIMALS}f"
    if "pads" in f:
        nominal_text = (
            f"{tag}: pitch {f['measured_mm']:{fmt}} mm; drawing "
            f"{drawing['min_mm']:{fmt}}-{drawing['max_mm']:{fmt}} mm{per_drawing}: "
            f"{_format_limit_result(f['nominal'])}"
        )
        pitch_order = f["fabricated"]
        if "reason" in pitch_order:
            return f"{nominal_text}; finished pitch unassessed: {pitch_order['reason']}"
        return (
            f"{nominal_text}; finished pitch {pitch_order['min_mm']:{fmt}}-"
            f"{pitch_order['max_mm']:{fmt}} mm (artwork only) per '{pitch_order['source']}': "
            f"min {_format_limit_result(pitch_order['min'])}, "
            f"max {_format_limit_result(pitch_order['max'])}"
        )

    order = f["order"]
    described = ["order"]
    if order.get("kind") == "guarantee":
        described.append("(guarantee)")
    if order.get("source"):
        described.append(f"per '{order['source']}'")
    values = {end: order[f"{end}_mm"] for end in ("min", "max") if f"{end}_mm" in order}
    if len(values) == 2:
        described.insert(1, f"{values['min']:{fmt}}-{values['max']:{fmt}} mm")
    elif values:
        described.insert(1, f"{next(iter(values))} {next(iter(values.values())):{fmt}} mm")

    def _end(end: str) -> str:
        result = order[end]
        if result["status"] == "unassessed":
            return f"{end} unassessed: {result['reason']}"
        return f"{end} {_format_limit_result(result)}"

    if "min" not in order:
        order_text = f"order unassessed: {order['reason']}"
    else:
        order_text = " ".join(described) + ": " + ", ".join(_end(end) for end in ("min", "max"))
    return (
        f"{tag}: hole {f['hole']['diameter_mm']:{fmt}} mm round; drawing "
        f"{drawing['min_mm']:{fmt}}-{drawing['max_mm']:{fmt}} mm{per_drawing}: "
        f"nominal {_format_limit_result(f['nominal'])}; {order_text}"
    )


def _mounting_finding_sort_key(
    f: dict,
) -> tuple[int, tuple, tuple[int, int, str], int]:
    """Failures first, then unassessed, then passes; ref/pad order within, a pair after its holes."""
    pair = int("pads" in f)
    key = _lead_finding_sort_key({**f, "pad": f["pads"][0] if pair else f["pad"]})
    return (*key, pair)


def _mounting_summary(
    holes: list[dict], pitches: list[dict], invalid: list[dict], order: _FinishedHoleOrder
) -> dict:
    """Counts behind the check's verdict, with the order evidence it applied."""
    records = [*holes, *pitches]
    order_unassessed = [f for f in holes if f.get("order", {}).get("status") == "unassessed"]
    return {
        "holes": len(holes),
        "pitch_pairs": len(pitches),
        "hole_to_hole_pitch_tolerance_mm": order.pitch_tolerance,
        "hole_to_hole_pitch_tolerance_source": order.pitch_source,
        "pitch_order_unassessed": sum(
            p.get("fabricated", {}).get("status") not in ("pass", "fail") for p in pitches
        ),
        "failed": sum(f["status"] == "fail" for f in records),
        "unassessed": sum(f["status"] == "unassessed" for f in records),
        "order_unassessed": len(order_unassessed),
        "invalid_declarations": len(invalid),
        "finished_hole_tolerance_mm": order.lower_mm,
        "finished_hole_tolerance_upper_mm": order.upper_mm,
        "finished_hole_tolerance_source": order.source,
    }


# ---------------------------------------------------------------------------
# SMD two-terminal land-pattern verification (Issue #10505)
# ---------------------------------------------------------------------------

# Measurements are reported to 3 decimals (0.001 mm = 1 um).  Dimensional
# equality uses +/-0.001 mm (1 um) against exact Decimal target values after
# 9-decimal normalization: this absorbs KiCad 4-decimal coordinate rounding and
# floating-point trig noise across rotated/mirrored placements while catching
# any genuine copper land-pattern discrepancy (>= 2 um).
_SMD_DIM_DECIMALS = 3
_SMD_DIM_TOLERANCE_MM = 0.001
_SMD_DIM_TOLERANCE_DEC = Decimal("0.001")
_SMD_MIN_PITCH_MM = 1e-6
_SMD_AXIS_ALIGN_TOL = 1e-3  # ~0.057 deg max deviation from terminal/transverse axes
_SUPPORTED_SMD_PAD_SHAPES = frozenset({"rect", "roundrect", "oval", "circle"})


def _pad_number_sort_key(pad_no: str) -> tuple[int, int, str]:
    """Sort numeric pad numbers numerically, then non-numeric lexicographically."""
    text = str(pad_no)
    return (0, int(text), "") if text.isdigit() else (1, 0, text)


def _smd_resolved_paste(
    aperture: SmdPasteAperture, pad: SmdPadTarget
) -> tuple[str, float, float, float, float]:
    """``(shape, x_mm, y_mm, width_mm, height_mm)`` of an aperture with its defaults taken from *pad*."""
    return (
        aperture.shape if aperture.shape is not None else pad.shape,
        aperture.x_mm if aperture.x_mm is not None else pad.x_mm,
        aperture.y_mm if aperture.y_mm is not None else pad.y_mm,
        aperture.width_mm,
        aperture.height_mm,
    )


def _smd_paste_record(aperture: SmdPasteAperture, pad: SmdPadTarget) -> dict:
    """Serialized form of a pad's stencil target, with its defaults resolved."""
    shape, x_mm, y_mm, width_mm, height_mm = _smd_resolved_paste(aperture, pad)
    return {
        "shape": shape,
        "x_mm": round(x_mm, _SMD_DIM_DECIMALS),
        "y_mm": round(y_mm, _SMD_DIM_DECIMALS),
        "width_mm": round(width_mm, _SMD_DIM_DECIMALS),
        "height_mm": round(height_mm, _SMD_DIM_DECIMALS),
    }


def _smd_numbered_pads_in_order(pattern: SmdLandPattern) -> list[tuple[str, SmdNumberedPad]]:
    """A numbered declaration's ``(pad number, target)`` pairs in numeric pad order."""
    assert pattern.pads is not None
    return sorted(pattern.pads.items(), key=lambda item: _pad_number_sort_key(item[0]))


def _smd_expected_record(pattern: SmdLandPattern) -> dict:
    """Serialized form of a declared SMD land pattern, in either declaration form."""
    from ..spec.schema import SMD_LIMITED_DIMENSIONS, SmdCompoundPadTarget

    if pattern.pads is not None:
        pads = []
        for number, target in _smd_numbered_pads_in_order(pattern):
            paste = pattern.effective_paste(number)
            row: dict = {"pad": number}
            if isinstance(target, SmdCompoundPadTarget):
                row["outline"] = target.outline.model_dump()
                frame = target.bounding_pad()
            else:
                frame = target
                row.update(
                    shape=target.shape,
                    x_mm=round(float(target.x_mm), _SMD_DIM_DECIMALS),
                    y_mm=round(float(target.y_mm), _SMD_DIM_DECIMALS),
                    width_mm=round(float(target.width_mm), _SMD_DIM_DECIMALS),
                    height_mm=round(float(target.height_mm), _SMD_DIM_DECIMALS),
                )
            if isinstance(paste, list):
                row["paste"] = [
                    part.model_dump(exclude_none=True)
                    for part in sorted(paste, key=_smd_window_signature)
                ]
            else:
                row["paste"] = _smd_paste_record(paste, frame) if paste is not None else None
            pads.append(row)
        record: dict = {"pads": pads, "source": pattern.source}
        drawing = _smd_numbered_drawing_limits(pattern)
        if drawing is not None:
            record["drawing_limits"] = _smd_declared_limits(drawing, _smd_numbered_dimensions())
        if pattern.project_limits is not None:
            record["project_limits"] = _smd_declared_limits(
                pattern.project_limits, _smd_numbered_dimensions()
            )
            record["project_limits_source"] = pattern.project_limits_source
        if pattern.fab_edge_allowance_mm is not None:
            record["fab_edge_allowance_mm"] = pattern.fab_edge_allowance_mm
        return record
    pad_depth, pad_width = pattern.pad_depth_mm, pattern.pad_width_mm
    assert pad_depth is not None and pad_width is not None  # validated two-terminal form
    record = {
        "pad_shape": pattern.pad_shape,
        "pad_depth_mm": round(pad_depth, _SMD_DIM_DECIMALS),
        "pad_width_mm": round(pad_width, _SMD_DIM_DECIMALS),
        "pitch_mm": round(float(pattern.resolved_pitch_decimal_mm()), _SMD_DIM_DECIMALS),
        "outer_span_mm": round(float(pattern.resolved_outer_span_decimal_mm()), _SMD_DIM_DECIMALS),
        "source": pattern.source,
    }
    if pattern.drawing_limits is not None:
        record["drawing_limits"] = _smd_declared_limits(
            pattern.drawing_limits, SMD_LIMITED_DIMENSIONS
        )
    if pattern.fab_edge_allowance_mm is not None:
        record["fab_edge_allowance_mm"] = pattern.fab_edge_allowance_mm
    return record


def _smd_numbered_dimensions() -> tuple[str, ...]:
    """The numbered-form limit dimensions (Issue #11162)."""
    from ..spec.schema import SMD_NUMBERED_DIMENSIONS

    return SMD_NUMBERED_DIMENSIONS


def _smd_numbered_drawing_limits(pattern: SmdLandPattern) -> SmdNumberedLimits | None:
    """A numbered pattern's numbered-form ``drawing_limits``; ``None`` when it declares none."""
    from ..spec.schema import SmdNumberedLimits

    limits = pattern.drawing_limits
    return limits if isinstance(limits, SmdNumberedLimits) else None


def _smd_declared_limits(
    limits: SmdDrawingLimits | SmdNumberedLimits, names: tuple[str, ...]
) -> dict[str, dict[str, float]]:
    """Serialized form of a limit block, by dimension."""

    declared: dict[str, dict[str, float]] = {}
    for name in names:
        limit = getattr(limits, name)
        if limit is not None:
            declared[name] = limit.model_dump(include={"min_mm", "max_mm"}, exclude_none=True)
    return declared


def _smd_limits_signature(
    limits: SmdDrawingLimits | SmdNumberedLimits | None, names: tuple[str, ...]
) -> tuple | None:
    """Canonical form of a limit block for :func:`_smd_pattern_signature`."""
    if limits is None:
        return None
    return tuple(
        (name, limit.min_mm, limit.max_mm)
        for name in names
        if (limit := getattr(limits, name)) is not None
    )


def _smd_window_signature(window: SmdStencilWindow) -> tuple:
    return (
        window.x_mm,
        window.y_mm,
        window.width_mm,
        window.height_mm,
        window.shape,
        window.corner_radius_mm or 0.0,
        window.source.strip(),
    )


def _smd_paste_signature(aperture: SmdPasteTarget | None) -> tuple | None:
    if aperture is None:
        return None
    if isinstance(aperture, list):
        return tuple(sorted(_smd_window_signature(window) for window in aperture))
    return (
        aperture.shape,
        None if aperture.x_mm is None else Decimal(str(aperture.x_mm)),
        None if aperture.y_mm is None else Decimal(str(aperture.y_mm)),
        Decimal(str(aperture.width_mm)),
        Decimal(str(aperture.height_mm)),
    )


def _smd_land_signature(target: SmdNumberedPad) -> tuple:
    from ..spec.schema import SmdCompoundPadTarget

    if isinstance(target, SmdCompoundPadTarget):
        from .smd_artwork import declared_copper

        return (
            "outline",
            target.outline.source.strip(),
            declared_copper(target.outline).simplify(0).normalize().wkb,
        )
    return (
        target.shape,
        Decimal(str(target.x_mm)),
        Decimal(str(target.y_mm)),
        Decimal(str(target.width_mm)),
        Decimal(str(target.height_mm)),
    )


def _smd_pattern_signature(pattern: SmdLandPattern) -> tuple:
    """Canonical key for checking whether two rows declare the same pattern."""
    from ..spec.schema import SMD_LIMITED_DIMENSIONS

    allowance = (
        None
        if pattern.fab_edge_allowance_mm is None
        else (
            Decimal(str(pattern.fab_edge_allowance_mm)),
            (pattern.fab_edge_allowance_source or "").strip(),
        )
    )
    if pattern.pads is not None:
        names = _smd_numbered_dimensions()
        return (
            "pads",
            tuple(
                (
                    number,
                    *_smd_land_signature(target),
                    _smd_paste_signature(target.paste),
                )
                for number, target in _smd_numbered_pads_in_order(pattern)
            ),
            _smd_paste_signature(pattern.paste),
            pattern.source.strip(),
            _smd_limits_signature(_smd_numbered_drawing_limits(pattern), names),
            _smd_limits_signature(pattern.project_limits, names),
            None
            if pattern.project_limits is None
            else (pattern.project_limits_source or "").strip(),
            allowance,
        )
    return (
        pattern.pad_shape,
        Decimal(str(pattern.pad_depth_mm)),
        Decimal(str(pattern.pad_width_mm)),
        pattern.resolved_pitch_decimal_mm(),
        pattern.resolved_outer_span_decimal_mm(),
        pattern.source.strip(),
        _smd_limits_signature(pattern.drawing_limits, SMD_LIMITED_DIMENSIONS),
        allowance,
    )


def _copper_smd_pads(fp: Footprint) -> list[Pad]:
    """Return copper-bearing SMD pads on *fp* (ignoring paste/mask-only pads)."""
    return [
        p
        for p in fp.pads
        if p.type == "smd" and any(str(layer).endswith(".Cu") for layer in (p.layers or ()))
    ]


def _measure_two_terminal_smd_copper(
    fp: Footprint,
) -> tuple[dict | None, dict | None, str | None]:
    """Measure a placed two-terminal SMD footprint after undoing rotation and flip.

    KiCad stores ``pad.position`` in footprint-local coordinates (already
    y-mirrored on ``B.Cu``) and ``pad.rotation`` in the board-absolute frame
    (already including ``fp.rotation``).  Subtracting ``fp.rotation`` recovers
    the footprint-local pad angle, and negating local ``y`` and local angle for
    ``B.Cu`` placements undoes front-to-back mirroring.

    Returns ``(rounded_measured, raw_measured, error_reason)``.
    """
    from ..core.geometry import rotate_pad_offset

    pads = _copper_smd_pads(fp)
    if len(pads) != 2:
        return (
            None,
            None,
            f"expected 2 copper SMD pads, found {len(pads)}; "
            "only two-terminal SMD chips are assessed",
        )

    p1, p2 = sorted(
        pads,
        key=lambda p: (_pad_number_sort_key(p.number), p.position[0], p.position[1]),
    )
    cu1 = {str(layer) for layer in p1.layers if str(layer).endswith(".Cu")}
    cu2 = {str(layer) for layer in p2.layers if str(layer).endswith(".Cu")}
    if not (cu1 & cu2) and "*.Cu" not in cu1 and "*.Cu" not in cu2:
        return (
            None,
            None,
            f"copper SMD pads {p1.number} ({', '.join(sorted(cu1))}) and "
            f"{p2.number} ({', '.join(sorted(cu2))}) are on different copper layers",
        )

    for pad in (p1, p2):
        if pad.shape not in _SUPPORTED_SMD_PAD_SHAPES:
            return (
                None,
                None,
                f"pad {pad.number} has unsupported shape '{pad.shape}'; "
                "only rect, roundrect, oval and circle pads are assessed",
            )
        if pad.size[0] <= 0 or pad.size[1] <= 0:
            return (
                None,
                None,
                f"pad {pad.number} has non-positive size ({pad.size[0]}, {pad.size[1]}) mm",
            )

    is_back = fp.layer == "B.Cu"

    def _undo_placement(pad: Pad) -> tuple[float, float, float]:
        lx, ly = float(pad.position[0]), float(pad.position[1])
        local_rot = float(pad.rotation) - float(fp.rotation)
        if is_back:
            return (lx, -ly, -local_rot)
        return (lx, ly, local_rot)

    ux1, uy1, rot1 = _undo_placement(p1)
    ux2, uy2, rot2 = _undo_placement(p2)

    dx = ux2 - ux1
    dy = uy2 - uy1
    pitch = math.hypot(dx, dy)
    if pitch < _SMD_MIN_PITCH_MM:
        return (None, None, "copper SMD pads have coincident centers; terminal axis is undefined")

    # Unit vectors along the terminal axis (u) and transverse axis (t).
    ux, uy = dx / pitch, dy / pitch
    tx, ty = -uy, ux

    raw_pads: list[dict] = []
    rounded_pads: list[dict] = []
    for pad, pad_rot in ((p1, rot1), (p2, rot2)):
        w, h = float(pad.size[0]), float(pad.size[1])
        if pad.shape == "circle":
            if abs(Decimal(f"{w:.9f}") - Decimal(f"{h:.9f}")) > _SMD_DIM_TOLERANCE_DEC:
                return (
                    None,
                    None,
                    f"circular pad {pad.number} has unequal axes ({w:.3f} x {h:.3f} mm)",
                )
            depth, width = w, h
        else:
            # Pad's size[0] axis in the unrotated, unmirrored footprint frame.
            wx, wy = rotate_pad_offset(1.0, 0.0, pad_rot)
            dot_u = abs(wx * ux + wy * uy)
            dot_t = abs(wx * tx + wy * ty)
            if dot_t <= _SMD_AXIS_ALIGN_TOL:
                depth, width = w, h
            elif dot_u <= _SMD_AXIS_ALIGN_TOL:
                depth, width = h, w
            else:
                return (
                    None,
                    None,
                    f"pad {pad.number} is not axis-aligned with the terminal axis "
                    f"(relative rotation {pad_rot:.2f} deg)",
                )
        raw_pads.append(
            {"pad": pad.number, "shape": pad.shape, "depth_mm": depth, "width_mm": width}
        )
        rounded_pads.append(
            {
                "pad": pad.number,
                "shape": pad.shape,
                "depth_mm": round(depth, _SMD_DIM_DECIMALS),
                "width_mm": round(width, _SMD_DIM_DECIMALS),
            }
        )

    # Outer copper span along the terminal axis.
    s1 = ux1 * ux + uy1 * uy
    s2 = ux2 * ux + uy2 * uy
    d1 = raw_pads[0]["depth_mm"]
    d2 = raw_pads[1]["depth_mm"]
    outer_span = max(s1 + d1 / 2.0, s2 + d2 / 2.0) - min(s1 - d1 / 2.0, s2 - d2 / 2.0)

    raw = {"pads": raw_pads, "pitch_mm": pitch, "outer_span_mm": outer_span}
    rounded = {
        "pads": rounded_pads,
        "pitch_mm": round(pitch, _SMD_DIM_DECIMALS),
        "outer_span_mm": round(outer_span, _SMD_DIM_DECIMALS),
    }
    return (rounded, raw, None)


def _dim_matches(measured_mm: float, expected_mm: Decimal) -> bool:
    """Compare a measured copper dimension against an exact target within +/-0.001 mm."""
    return abs(Decimal(f"{measured_mm:.9f}") - expected_mm) <= _SMD_DIM_TOLERANCE_DEC


_SMD_LIMIT_DECIMALS = 6


def _smd_measured_features(raw: dict) -> list[tuple[str, str, Decimal]]:
    """``(feature, dimension, value)`` of every dimension a drawing can limit, from placed copper.

    Both lands appear separately so an unequal pair is checked land by land, and
    the inner gap is ``pitch - (d1 + d2) / 2`` of those two actual lands.
    """
    pads = raw["pads"]
    features: list[tuple[str, str, Decimal]] = []
    for pad in pads:
        for key, dimension in (("depth_mm", "pad_depth"), ("width_mm", "pad_width")):
            features.append((f"pad {pad['pad']} {key}", dimension, Decimal(f"{pad[key]:.9f}")))
    depth1 = Decimal(f"{pads[0]['depth_mm']:.9f}")
    depth2 = Decimal(f"{pads[1]['depth_mm']:.9f}")
    features.append(
        ("inner_gap_mm", "inner_gap", Decimal(f"{raw['pitch_mm']:.9f}") - (depth1 + depth2) / 2)
    )
    features.append(("outer_span_mm", "outer_span", Decimal(f"{raw['outer_span_mm']:.9f}")))
    return features


def _smd_limit_float(value: Decimal) -> float:
    return round(float(value), _SMD_LIMIT_DECIMALS)


class _SmdLimitCheck(dict):
    """A limit-check record that also keeps each feature's exact margin.

    The ``features`` records are rounded for display (``_SMD_LIMIT_DECIMALS``),
    so anything derived from a margin -- the Issue #11274 edge budget -- reads
    ``exact_margins`` instead, one ``Decimal`` per ``features`` record in the
    same order.  It is an attribute, not a key, so the serialised record is
    unchanged.
    """

    exact_margins: list[Decimal]


def _smd_limit_record(
    feature: str, value: Decimal, limit: DimensionLimits | SmdLandDimensionLimit, band: Decimal
) -> tuple[dict, Decimal]:
    """One feature's fit inside a drawing limit, with its limiting bound and signed margin.

    Returns the display record and the exact, unrounded margin it was judged on.

    The checked copper spans ``value +/- band``: zero for the artwork itself,
    twice the edge allowance for finished copper.  The span is floored at zero
    because copper has no negative extent.  The comparison is exact and
    inclusive, and the margin is the distance from the span to the nearer,
    limiting bound, negative when the span lies outside it: a drawing limit is a
    requirement, not a nominal to be matched within a tolerance, and margins
    such as -0.0008 mm are what the check exists to report.  Records keep six
    decimals (``_SMD_LIMIT_DECIMALS``) for that reason.
    """
    low = max(Decimal(0), value - band)
    high = value + band
    margins = []
    if limit.min_mm is not None:
        margins.append(("min", limit.min_mm, low - Decimal(str(limit.min_mm))))
    if limit.max_mm is not None:
        margins.append(("max", limit.max_mm, Decimal(str(limit.max_mm)) - high))
    bound, limit_mm, margin = min(margins, key=lambda candidate: candidate[2])
    record = {
        "feature": feature,
        "status": "pass" if margin >= 0 else "fail",
        "value_mm": _smd_limit_float(value),
        "min_mm": _smd_limit_float(low),
        "max_mm": _smd_limit_float(high),
        "bound": bound,
        "limit_mm": limit_mm,
        "margin_mm": _smd_limit_float(margin),
    }
    return record, margin


def _smd_limit_check(
    features: list[tuple[str, str, Decimal]],
    limits: SmdDrawingLimits | SmdNumberedLimits,
    *,
    band: Decimal = Decimal(0),
    **context: object,
) -> _SmdLimitCheck:
    """Fit of every limited feature inside its drawing limit, as one check record."""
    records: list[dict] = []
    exact_margins: list[Decimal] = []
    for feature, dimension, value in features:
        limit = getattr(limits, dimension)
        if limit is not None:
            record, margin = _smd_limit_record(feature, value, limit, band)
            records.append(record)
            exact_margins.append(margin)
    check = _SmdLimitCheck(
        {
            "status": "fail" if any(record["status"] == "fail" for record in records) else "pass",
            **context,
            "features": records,
        }
    )
    check.exact_margins = exact_margins
    return check


def _smd_numbered_features(local: dict[str, _SmdLocalPad]) -> list[tuple[str, str, Decimal]]:
    """``(feature, dimension, value)`` of every dimension a numbered limit can declare, from placed copper.

    Each land's shorter and longer bounding-box extent is reported land by
    land, and each adjacent pair's gap is the edge-to-edge distance between the
    two placed lands (Issue #11162), so unequal artwork is caught land by land.
    """
    from ..spec.schema import adjacent_land_gaps, land_box

    features: list[tuple[str, str, Decimal]] = []
    boxes: list[tuple[str, LandBox]] = []
    for number, pad in local.items():
        width, height = Decimal(f"{pad.width:.9f}"), Decimal(f"{pad.height:.9f}")
        features.append((f"pad {number} width", "land_width", min(width, height)))
        features.append((f"pad {number} length", "land_length", max(width, height)))
        boxes.append(
            (number, land_box(Decimal(f"{pad.x:.9f}"), Decimal(f"{pad.y:.9f}"), width, height))
        )
    for first, second, gap in adjacent_land_gaps(boxes):
        features.append((f"gap {first}-{second}", "adjacent_gap", gap))
    return features


def _smd_numbered_limit_check(
    features: list[tuple[str, str, Decimal]],
    blocks: list[tuple[str, SmdNumberedLimits, str]],
    *,
    band: Decimal = Decimal(0),
    **context: object,
) -> _SmdLimitCheck:
    """Fit of every limited feature inside each declared limit block, records tagged by origin.

    Each record carries ``origin`` -- ``"drawing"`` for the manufacturer's
    ``drawing_limits``, ``"project"`` for the project's own constraint -- and
    the ``source`` it is cited by, so a drawing maximum and a project minimum
    on one dimension stay separate results.
    """
    dimensions = {feature: dimension for feature, dimension, _value in features}
    records: list[dict] = []
    exact_margins: list[Decimal] = []
    for origin, limits, source in blocks:
        block = _smd_limit_check(features, limits, band=band)
        exact_margins.extend(block.exact_margins)
        for record in block["features"]:
            records.append(
                {
                    **record,
                    "dimension": dimensions[record["feature"]],
                    "origin": origin,
                    "source": source,
                }
            )
    check = _SmdLimitCheck(
        {
            "status": "fail" if any(record["status"] == "fail" for record in records) else "pass",
            **context,
            "features": records,
        }
    )
    check.exact_margins = exact_margins
    return check


# The Issue #11274 ``edge_budget`` record is the engineer's derived design
# budget: the largest symmetric per-edge copper movement the plotted artwork's
# margins permit.  It is neither the proposed order tolerance
# (``fab_edge_allowance_mm``, which the conditional ``finished`` stage
# verifies) nor a supplier's accepted process, which nothing here models.
_SMD_EDGE_BUDGET_BASIS = "derived_design_budget"
_SMD_EDGE_BUDGET_NOTE = "derived design budget, not a fabricator capability"
# Per-site budget lines ``kct export`` prints for a passing check, as ``details`` caps components.
_SMD_EDGE_BUDGET_SITE_LINES = 40


def _smd_edge_budget_floor(value: Decimal) -> float:
    """*value* rounded down to the limit records' six decimals: an upper limit is never rounded up."""
    quantum = Decimal(1).scaleb(-_SMD_LIMIT_DECIMALS)
    return float(value.quantize(quantum, rounding=ROUND_FLOOR))


def _smd_edge_budget_entry(record: dict) -> dict:
    """The ``limiting``/``failed`` projection of one limit record: feature, bound, limit and origin."""
    entry = {"feature": record["feature"], "bound": record["bound"], "limit_mm": record["limit_mm"]}
    if "origin" in record:
        entry["origin"] = record["origin"]
    return entry


def _smd_edge_budget(artwork: dict) -> dict:
    """The per-edge budget one finding's artwork limit check supports (Issue #11274).

    ``_smd_limit_check`` spans ``value +/- band`` and the finished stage uses
    ``band = 2 x`` the allowance, so the budget is the smallest artwork margin
    over every limited feature, halved, and every feature tied at that minimum
    is named because any one of them alone is breached beyond it.  A feature
    already outside its window leaves no budget at all (``fail``, never a
    negative number) and an artwork check that could not be fully measured
    stays ``unassessed`` rather than reporting a budget derived from the
    features that were.  A ``min`` bound at or below zero cannot bind, since
    the span is floored at zero, and is skipped.  Derived from the artwork
    check alone, so a declared ``fab_edge_allowance_mm`` never changes it.

    The published figure is an upper limit a reader copies into
    ``fab_edge_allowance_mm``, so it must itself pass the inclusive finished
    check: it is computed from the check's exact margins (not the
    display-rounded ``margin_mm``) and rounded *down* to the record's six
    decimals, never to nearest.  A hand-built record with no exact margins
    falls back to its ``margin_mm``.
    """
    budget: dict = {
        "basis": _SMD_EDGE_BUDGET_BASIS,
        "status": "pass",
        "max_edge_allowance_mm": None,
        "limiting": [],
        "failed": [],
        "reason": None,
    }
    if artwork["status"] == "unassessed":
        budget["status"] = "unassessed"
        budget["reason"] = artwork["reason"]
        return budget
    failed = [record for record in artwork["features"] if record["status"] == "fail"]
    if failed:
        budget["status"] = "fail"
        budget["failed"] = [_smd_edge_budget_entry(record) for record in failed]
        budget["reason"] = "nominal artwork lies outside its declared limits: " + ", ".join(
            record["feature"] for record in failed
        )
        return budget
    exact = getattr(artwork, "exact_margins", None)
    if exact is None:
        exact = [Decimal(str(record["margin_mm"])) for record in artwork["features"]]
    bindable = [
        (record, margin)
        for record, margin in zip(artwork["features"], exact, strict=True)
        if not (record["bound"] == "min" and record["limit_mm"] <= 0)
    ]
    if not bindable:
        budget["status"] = "unassessed"
        budget["reason"] = "no declared limit can constrain a copper edge"
        return budget
    smallest = min(margin for _record, margin in bindable)
    budget["max_edge_allowance_mm"] = _smd_edge_budget_floor(smallest / 2)
    budget["limiting"] = [
        _smd_edge_budget_entry(record) for record, margin in bindable if margin == smallest
    ]
    return budget


def _smd_board_edge_budget(findings: list[dict]) -> dict | None:
    """Board-level ``edge_budget`` over every finding that declares limits; ``None`` when none does.

    The board budget is the smallest passing finding's budget, naming every
    reference tied at it.  It is ``None`` the moment any limited finding is
    unassessed or fails, and the reference lists say why, so a budget is never
    reported from a subset of the board's limited sites.
    """
    limited = [f for f in findings if "edge_budget" in f]
    if not limited:
        return None
    failed = [f["reference"] for f in limited if f["edge_budget"]["status"] == "fail"]
    unassessed = [f["reference"] for f in limited if f["edge_budget"]["status"] == "unassessed"]
    passing = [f for f in limited if f["edge_budget"]["status"] == "pass"]
    budget: dict = {
        "basis": _SMD_EDGE_BUDGET_BASIS,
        "max_edge_allowance_mm": None,
        "limiting_references": [],
        "failed_references": failed,
        "unassessed_references": unassessed,
    }
    if failed or unassessed or not passing:
        return budget
    # Each site's figure is already rounded down; the smallest is republished as is.
    smallest = min(Decimal(str(f["edge_budget"]["max_edge_allowance_mm"])) for f in passing)
    budget["max_edge_allowance_mm"] = float(smallest)
    budget["limiting_references"] = [
        f["reference"]
        for f in passing
        if Decimal(str(f["edge_budget"]["max_edge_allowance_mm"])) == smallest
    ]
    return budget


def _smd_mpn_source(mpn: str | None, pcb_mpn: str | None) -> str | None:
    """Where a finding's part-number evidence comes from; ``None`` when it has none."""
    if mpn:
        return "bom_entries"
    return "pcb_property" if pcb_mpn else None


# ---------------------------------------------------------------------------
# SMD numbered-pad land-pattern verification (Issue #11021)
# ---------------------------------------------------------------------------

# The checks a numbered declaration can request, in report order.  ``copper``
# compares the placed copper lands; ``stencil`` compares the paste apertures
# and is requested only by a declaration that names a paste target.
_SMD_PASTE_CHECKS = ("copper", "stencil")
# The Issue #11162 limit checks a numbered declaration adds when it declares
# ``drawing_limits`` or ``project_limits``: the placed artwork's fit inside each
# declared limit, and with a ``fab_edge_allowance_mm`` the conditional
# finished-copper fit.  They never enter ``coverage``, which names the copper
# and stencil evidence the supplied board and preset can bear on.
_SMD_NUMBERED_LIMIT_CHECKS = ("artwork", "finished")
_SMD_PASTE_ZERO_INHERITS_BEFORE = 20240202
_SMD_DETAIL_PAD_LIMIT = 8


@dataclass(frozen=True)
class _SmdPasteContext:
    """What the board and the target preset supply about solder paste (Issue #11021)."""

    zero_inherits: bool
    fp_margin: float | None
    fp_ratio: float | None
    board_margin: float | None
    board_ratio: float | None
    board_paste_layer: str | None
    preset_plots_paste: bool
    preset_name: str


@dataclass(frozen=True)
class _SmdLocalPad:
    """One pad's geometry after undoing placement rotation and front-to-back mirroring."""

    number: str
    shape: str
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True)
class _SmdAperture:
    """A resolved paste aperture: its local geometry and where it was read."""

    geometry: _SmdLocalPad
    source: str


def _smd_face(fp: Footprint) -> str:
    """``"F"`` or ``"B"``: the side the footprint is mounted on."""
    return "B" if fp.layer == "B.Cu" else "F"


def _smd_preset_plots_paste(manufacturer: str) -> bool:
    """Whether the target manufacturer preset plots solder paste; unknown presets do."""
    from .gerber import MANUFACTURER_PRESETS

    preset = MANUFACTURER_PRESETS.get(manufacturer.lower())
    return True if preset is None else preset.config.include_solderpaste


def _smd_paste_context(
    fp: Footprint, pcb: PCB | None, preset_plots_paste: bool, preset_name: str
) -> _SmdPasteContext:
    """Collect the paste clearance defaults and stencil evidence available for *fp*."""
    setup = pcb.setup if pcb is not None else None
    paste_layer = f"{_smd_face(fp)}.Paste"
    board_paste_layer: str | None = None
    if pcb is not None and any(layer.name == paste_layer for layer in pcb.layers.values()):
        board_paste_layer = paste_layer
    return _SmdPasteContext(
        zero_inherits=pcb is not None and 0 < pcb._file_version() < _SMD_PASTE_ZERO_INHERITS_BEFORE,
        fp_margin=fp.solder_paste_margin,
        fp_ratio=fp.solder_paste_ratio,
        board_margin=setup.pad_to_paste_clearance if setup is not None else None,
        board_ratio=setup.pad_to_paste_clearance_ratio if setup is not None else None,
        board_paste_layer=board_paste_layer,
        preset_plots_paste=preset_plots_paste,
        preset_name=preset_name,
    )


def _smd_resolve_paste_value(
    pad_value: float | None, fp_value: float | None, board_value: float | None, zero_inherits: bool
) -> float:
    """Pad, then footprint, then board paste clearance; a local ``0`` inherits only on old boards."""
    for value in (pad_value, fp_value, board_value):
        if value is not None and not (zero_inherits and value == 0):
            return value
    return 0.0


def _smd_local_rotation(pad: Pad, fp: Footprint) -> float:
    """The pad's angle in the unflipped footprint-local frame."""
    local_rot = float(pad.rotation) - float(fp.rotation)
    return -local_rot if fp.layer == "B.Cu" else local_rot


def _smd_local_extents(pad: Pad, fp: Footprint) -> tuple[float, float] | None:
    """``pad.size`` as (local X extent, local Y extent); ``None`` when the pad is skewed."""
    from ..core.geometry import rotate_pad_offset

    w, h = float(pad.size[0]), float(pad.size[1])
    if w <= 0 or h <= 0:
        return None
    if pad.shape == "circle":
        return (w, h)
    wx, wy = rotate_pad_offset(1.0, 0.0, _smd_local_rotation(pad, fp))
    if abs(wy) <= _SMD_AXIS_ALIGN_TOL:
        return (w, h)
    if abs(wx) <= _SMD_AXIS_ALIGN_TOL:
        return (h, w)
    return None


def _smd_local_pad(pad: Pad, fp: Footprint) -> tuple[_SmdLocalPad | None, str | None]:
    """Undo placement on one pad: ``(geometry, None)``, or ``(None, unassessed_reason)``."""
    if pad.shape not in _SUPPORTED_SMD_PAD_SHAPES:
        return None, (
            f"pad {pad.number} has unsupported shape '{pad.shape}'; "
            "only rect, roundrect, oval and circle pads are assessed"
        )
    w, h = float(pad.size[0]), float(pad.size[1])
    if w <= 0 or h <= 0:
        return None, f"pad {pad.number} has non-positive size ({w}, {h}) mm"
    if pad.shape == "circle":
        if abs(Decimal(f"{w:.9f}") - Decimal(f"{h:.9f}")) > _SMD_DIM_TOLERANCE_DEC:
            return None, f"circular pad {pad.number} has unequal axes ({w:.3f} x {h:.3f} mm)"
        width, height = w, h
    else:
        extents = _smd_local_extents(pad, fp)
        if extents is None:
            skew = math.remainder(_smd_local_rotation(pad, fp), 360.0)
            return None, (
                f"pad {pad.number} is rotated {skew:.2f} deg in the footprint frame; "
                "only 90-degree multiples are assessed"
            )
        width, height = extents
    lx, ly = float(pad.position[0]), float(pad.position[1])
    return _SmdLocalPad(
        pad.number, pad.shape, lx, -ly if fp.layer == "B.Cu" else ly, width, height
    ), None


def _smd_compound_frame(number: str, artwork: BaseGeometry) -> _SmdLocalPad:
    """The bounding frame of a compound land's placed artwork, as a numbered limit measures it.

    The placed counterpart of ``SmdCompoundPadTarget.bounding_pad``: the same
    frame the declared outline is validated against the limits with, so the
    placed check measures what the declaration promised (Issue #11314).
    """
    left, bottom, right, top = artwork.bounds
    return _SmdLocalPad(
        number, "outline", (left + right) / 2, (bottom + top) / 2, right - left, top - bottom
    )


def _smd_compare_local(
    geometry: _SmdLocalPad,
    shape: str,
    x: Decimal,
    y: Decimal,
    width: Decimal,
    height: Decimal,
    label: str,
) -> tuple[dict, list[str]]:
    """Compare one measured land against its target in the footprint-local frame.

    Every field is compared directly, so a displaced pad's deviation stays on
    that pad: nothing is fitted to a centroid or a least-squares rotation.
    Returns ``(record, mismatched_fields)``.
    """
    record: dict = {
        "pad": geometry.number,
        "status": "pass",
        "shape": geometry.shape,
        "x_mm": round(geometry.x, _SMD_DIM_DECIMALS),
        "y_mm": round(geometry.y, _SMD_DIM_DECIMALS),
        "width_mm": round(geometry.width, _SMD_DIM_DECIMALS),
        "height_mm": round(geometry.height, _SMD_DIM_DECIMALS),
        "dx_mm": 0.0,
        "dy_mm": 0.0,
        "dwidth_mm": 0.0,
        "dheight_mm": 0.0,
        "mismatched_fields": [],
    }
    mismatched: list[str] = []
    if geometry.shape != shape:
        mismatched.append(f"{label} shape")
    for key, measured, expected in (
        ("x_mm", geometry.x, x),
        ("y_mm", geometry.y, y),
        ("width_mm", geometry.width, width),
        ("height_mm", geometry.height, height),
    ):
        deviation = Decimal(f"{measured:.9f}") - expected
        record[f"d{key}"] = round(float(deviation), 6) if deviation else 0.0
        if abs(deviation) > _SMD_DIM_TOLERANCE_DEC:
            mismatched.append(f"{label} {key}")
    record["mismatched_fields"] = mismatched
    if mismatched:
        record["status"] = "fail"
    return record, mismatched


def _smd_pad_has_paste(pad: Pad, face: str) -> bool:
    layers = {str(layer) for layer in pad.layers}
    return "*.Paste" in layers or f"{face}.Paste" in layers


def _smd_paste_only_pads(fp: Footprint, face: str) -> list[Pad]:
    """SMD pads that open ``<face>.Paste`` and carry no copper (Issue #11021)."""
    return [
        p
        for p in fp.pads
        if p.type == "smd"
        and not any(str(layer).endswith(".Cu") for layer in p.layers)
        and _smd_pad_has_paste(p, face)
    ]


def _smd_contained_apertures(
    anonymous: list[Pad], pad: Pad, extents: tuple[float, float], fp: Footprint
) -> list[Pad] | None:
    """Unnumbered paste-only pads whose land lies within *pad*'s.

    Returns ``None`` when an unnumbered aperture sits on this land but cannot
    be measured, so the caller reports the stencil unassessed rather than
    guessing.  Mirrors the separate-aperture-over-a-land reading of #10323.
    """
    cx, cy = float(pad.position[0]), float(pad.position[1])
    if fp.layer == "B.Cu":
        cy = -cy
    half_w, half_h = extents[0] / 2.0, extents[1] / 2.0
    contained: list[Pad] = []
    for candidate in anonymous:
        px, py = float(candidate.position[0]), float(candidate.position[1])
        if fp.layer == "B.Cu":
            py = -py
        if (
            abs(px - cx) > half_w + _SMD_DIM_TOLERANCE_MM
            or abs(py - cy) > half_h + _SMD_DIM_TOLERANCE_MM
        ):
            continue
        local, _reason = _smd_local_pad(candidate, fp)
        if local is None:
            return None
        if (
            abs(px - cx) + local.width / 2.0 <= half_w + _SMD_DIM_TOLERANCE_MM
            and abs(py - cy) + local.height / 2.0 <= half_h + _SMD_DIM_TOLERANCE_MM
        ):
            contained.append(candidate)
    return contained


def _smd_resolve_aperture(
    pad: Pad,
    copper: _SmdLocalPad | None,
    copper_reason: str | None,
    paste_only: list[Pad],
    ctx: _SmdPasteContext,
    fp: Footprint,
) -> tuple[_SmdAperture | None, str | None]:
    """Resolve the single paste aperture of one copper land.

    An aperture is read from the land itself when it opens the paste layer
    (plotted along each local axis ``d`` as ``d + 2 * (clearance + ratio * d)``,
    black-box verified against kicad-cli 10.0.8), else from a paste-only pad of
    the same number, else from the one unnumbered paste-only pad within the
    land.  Returns ``(aperture, None)``; ``(None, reason)`` when the aperture
    cannot be attributed or measured; ``(None, None)`` when the land has none.
    """
    face = _smd_face(fp)
    on_pad = _smd_pad_has_paste(pad, face)
    numbered = [p for p in paste_only if p.number == pad.number]
    anonymous = [p for p in paste_only if not p.number]
    contained: list[Pad] = []
    if anonymous:
        extents = _smd_local_extents(pad, fp)
        if extents is None:
            return None, (
                f"paste aperture for pad {pad.number} cannot be resolved: this land has "
                "no axis-aligned bounding box for its unnumbered paste-only pad"
            )
        resolved = _smd_contained_apertures(anonymous, pad, extents, fp)
        if resolved is None:
            return None, (
                f"paste aperture for pad {pad.number} cannot be resolved: an unnumbered "
                "paste-only pad on this land is not measurable"
            )
        contained = resolved
    separate = len(numbered) + len(contained)
    if on_pad and separate:
        return None, (
            f"pad {pad.number} plots paste on its copper land and carries "
            f"{separate} separate paste aperture(s)"
        )
    if on_pad:
        if copper is None:
            return None, f"paste aperture on pad {pad.number} is not determinable: {copper_reason}"
        abs_mm = _smd_resolve_paste_value(
            pad.solder_paste_margin, ctx.fp_margin, ctx.board_margin, ctx.zero_inherits
        )
        ratio = _smd_resolve_paste_value(
            pad.solder_paste_margin_ratio, ctx.fp_ratio, ctx.board_ratio, ctx.zero_inherits
        )
        paste_w = copper.width + 2.0 * (abs_mm + ratio * copper.width)
        paste_h = copper.height + 2.0 * (abs_mm + ratio * copper.height)
        if paste_w <= 0 or paste_h <= 0:
            return None, None
        return _SmdAperture(replace(copper, width=paste_w, height=paste_h), "pad"), None
    if numbered and contained:
        return (
            None,
            f"pad {pad.number} has both a numbered and an unnumbered separate paste aperture",
        )
    if len(numbered) > 1:
        return None, f"pad {pad.number} has {len(numbered)} numbered paste apertures"
    if len(contained) > 1:
        return None, (
            f"pad {pad.number} has {len(contained)} split paste windows; "
            "only a single aperture per land is assessed"
        )
    chosen = numbered[0] if numbered else (contained[0] if contained else None)
    if chosen is None:
        return None, None
    local, reason = _smd_local_pad(chosen, fp)
    if local is None:
        return None, f"paste aperture for pad {pad.number} is not measurable: {reason}"
    # The aperture is reported under the copper land's pin number, not the
    # paste-only pad's own (often empty) number.
    return _SmdAperture(replace(local, number=pad.number), "paste_only_pad"), None


def _smd_unassessed_check(reason: str) -> dict:
    """A check record for evidence that could not be assessed at all."""
    return {
        "status": "unassessed",
        "reason": reason,
        "missing_pads": [],
        "extra_pads": [],
        "unassessed_pads": [],
        "mismatched_fields": [],
    }


def _smd_artwork_unassessed(number: str, reason: str) -> tuple[dict, list[str]]:
    return {"pad": number, "status": "unassessed", "reason": reason, "mismatched_fields": []}, []


def _smd_window_comparison(
    number: str,
    target: SmdNumberedPad,
    aperture: SmdPasteTarget,
    fp: Footprint,
    lands: list[Pad],
    paste_only: list[Pad],
    ctx: _SmdPasteContext,
) -> tuple[dict, list[str]]:
    from shapely import union_all  # type: ignore[import-untyped]

    from ..spec.schema import SmdCompoundPadTarget, SmdStencilWindow
    from .smd_artwork import artwork_comparison, copper_artwork, declared_window, paste_artwork

    face = _smd_face(fp)
    try:
        if isinstance(aperture, list):
            windows = aperture
        else:
            assert isinstance(target, SmdCompoundPadTarget)
            shape, x, y, width, height = _smd_resolved_paste(aperture, target.bounding_pad())
            if shape == "roundrect":
                raise ValueError("roundrect stencil artwork requires a declared corner radius")
            windows = [
                SmdStencilWindow.model_validate(
                    {
                        "shape": shape,
                        "x_mm": x,
                        "y_mm": y,
                        "width_mm": width,
                        "height_mm": height,
                        "source": target.outline.source,
                    }
                )
            ]
        expected = [declared_window(w) for w in windows]
        candidates = [pad for pad in lands if _smd_pad_has_paste(pad, face)]
        candidates.extend(pad for pad in paste_only if pad.number in (number, ""))
        land = None
        other_lands = None
        pieces = []
        for pad in candidates:
            margin = _smd_resolve_paste_value(
                pad.solder_paste_margin, ctx.fp_margin, ctx.board_margin, ctx.zero_inherits
            )
            ratio = _smd_resolve_paste_value(
                pad.solder_paste_margin_ratio, ctx.fp_ratio, ctx.board_ratio, ctx.zero_inherits
            )
            shape = paste_artwork(pad, fp, margin, ratio)
            if not pad.number:
                if land is None:
                    land = copper_artwork(lands, fp)
                if not land.intersection(shape).area:
                    continue
                if other_lands is None:
                    other_lands = [
                        p
                        for p in _copper_smd_pads(fp)
                        if p.number != number
                        and any(str(layer) in (f"{face}.Cu", "*.Cu") for layer in p.layers)
                    ]
                if any(copper_artwork([p], fp).intersection(shape).area for p in other_lands):
                    raise ValueError(
                        f"an unnumbered paste window overlaps pad {number} and another copper land"
                    )
            pieces.append(shape)
        return artwork_comparison(
            number, expected, union_all(pieces), stencil=True, tolerance=_SMD_DIM_TOLERANCE_MM
        )
    except ValueError as error:
        return _smd_artwork_unassessed(number, str(error))


def _smd_check_record(
    mismatched: list[str], records: list[dict], missing: list[str], extra: list[str]
) -> dict:
    """Summarize one check: a mismatch fails it, otherwise an unmeasured pad leaves it unassessed."""
    unassessed = [
        {"pad": record["pad"], "reason": record["reason"]}
        for record in records
        if record["status"] == "unassessed"
    ]
    return {
        "status": "fail" if mismatched else ("unassessed" if unassessed else "pass"),
        "reason": "; ".join(item["reason"] for item in unassessed) or None,
        "missing_pads": list(missing),
        "extra_pads": list(extra),
        "unassessed_pads": unassessed,
        "mismatched_fields": list(mismatched),
    }


def _smd_finalize_numbered(finding: dict, checks: dict[str, dict], measured: dict) -> dict:
    """Derive the finding's status, coverage and reason from its per-check records."""
    statuses = {check["status"] for check in checks.values()}
    status = (
        "fail" if "fail" in statuses else ("unassessed" if "unassessed" in statuses else "pass")
    )
    unassessed = [
        (name, check["reason"]) for name, check in checks.items() if check["status"] == "unassessed"
    ]
    if len(checks) == 1:
        reason = unassessed[0][1] if unassessed else None
    else:
        reason = "; ".join(f"{name}: {why}" for name, why in unassessed) or None
    finding.update(
        {
            "coverage": [
                name
                for name in _SMD_PASTE_CHECKS
                if checks.get(name, {}).get("status") in ("pass", "fail")
            ],
            "checks": checks,
            "measured": measured,
            # The copper check owns the pin inventory: which declared pins are
            # absent and which placed pads the drawing does not name.
            "missing_pads": list(checks.get("copper", {}).get("missing_pads", ())),
            "extra_pads": list(checks.get("copper", {}).get("extra_pads", ())),
            # Every check contributes its own offending fields, in check order.
            "mismatched_fields": [
                field for check in checks.values() for field in check.get("mismatched_fields", ())
            ],
            "status": status,
            "reason": reason,
        }
    )
    artwork = checks.get("artwork")
    if artwork is not None:
        finding["edge_budget"] = _smd_edge_budget(artwork)
    return finding


def _smd_numbered_limit_blocks(pattern: SmdLandPattern) -> list[tuple[str, SmdNumberedLimits, str]]:
    """``(origin, limits, source)`` for each numbered-form limit block the pattern declares."""
    blocks: list[tuple[str, SmdNumberedLimits, str]] = []
    drawing = _smd_numbered_drawing_limits(pattern)
    if drawing is not None:
        blocks.append(("drawing", drawing, pattern.source))
    if pattern.project_limits is not None:
        blocks.append(("project", pattern.project_limits, pattern.project_limits_source or ""))
    return blocks


def _smd_numbered_limit_checks(
    checks: dict[str, dict],
    pattern: SmdLandPattern,
    local: dict[str, _SmdLocalPad],
    order: list[tuple[str, SmdNumberedPad]],
    copper_reasons: dict[str, str],
) -> None:
    """Add the Issue #11122-style limit checks of a numbered declaration to *checks*.

    Both are computed from the placed lands in the footprint-local frame: the
    artwork's fit inside every declared limit (band zero) and, only with a
    ``fab_edge_allowance_mm``, the conditional finished-copper fit (band
    ``2 x`` the allowance, so a gap finishes at the minimum of its interval).
    Without an allowance there is no finished-copper result at all.  A declared
    land without measured copper leaves a passing check ``unassessed``; an
    evaluated feature that fails is still a failure.
    """
    blocks = _smd_numbered_limit_blocks(pattern)
    if not blocks:
        return
    features = _smd_numbered_features(local)
    stages: list[tuple[str, Decimal, dict]] = [("artwork", Decimal(0), {})]
    allowance = pattern.fab_edge_allowance_mm
    if allowance is not None:
        stages.append(
            (
                "finished",
                2 * Decimal(str(allowance)),
                {
                    "conditional": True,
                    "edge_allowance_mm": allowance,
                    "edge_allowance_source": pattern.fab_edge_allowance_source,
                },
            )
        )
    unmeasured = [number for number, _target in order if number not in local]
    declared = {
        name
        for _origin, limits, _source in blocks
        for name in _smd_numbered_dimensions()
        if getattr(limits, name) is not None
    }
    for stage, band, context in stages:
        check = _smd_numbered_limit_check(features, blocks, band=band, **context)
        check["mismatched_fields"] = [
            f"{record['feature']} ({stage}, {record['origin']})"
            for record in check["features"]
            if record["status"] == "fail"
        ]
        if check["status"] == "pass":
            reasons = [
                copper_reasons.get(number) or f"pad {number} is not placed" for number in unmeasured
            ]
            if "adjacent_gap" in declared and not any(
                dimension == "adjacent_gap" for _feature, dimension, _value in features
            ):
                reasons.append("adjacent_gap is declared but no two lands face each other")
            if reasons:
                check["status"] = "unassessed"
                check["reason"] = f"land limits cannot be fully measured: {'; '.join(reasons)}"
        checks[stage] = check


def _smd_numbered_limits_unassessed(
    checks: dict[str, dict], pattern: SmdLandPattern, reason: str
) -> None:
    """Mark a numbered declaration's limit checks unassessed when its lands cannot be attributed."""
    if not _smd_numbered_limit_blocks(pattern):
        return
    for stage in _SMD_NUMBERED_LIMIT_CHECKS:
        if stage == "finished" and pattern.fab_edge_allowance_mm is None:
            continue
        checks[stage] = {
            "status": "unassessed",
            "reason": f"land limits cannot be measured: {reason}",
            "features": [],
            "mismatched_fields": [],
        }


def _smd_numbered_pads_finding(
    fp: Footprint,
    pattern: SmdLandPattern,
    mpn: str | None,
    pcb_mpn: str | None,
    ctx: _SmdPasteContext,
) -> dict:
    """Build one per-component finding for a numbered multi-pad declaration (Issue #11021).

    Each copper land is compared in the unflipped footprint-local frame after
    undoing the placement rotation and a ``B.Cu`` front-to-back mirror, so the
    same physical pattern measures identically on either side at any
    90-degree placement.  Pin numbers are matched one to one; nothing is fitted.
    """
    from ..spec.schema import SmdCompoundPadTarget

    declared = pattern.pads
    assert declared is not None
    finding: dict = {
        "reference": fp.reference,
        "mpn": mpn,
        "pcb_mpn": pcb_mpn,
        "mpn_source": _smd_mpn_source(mpn, pcb_mpn),
        "footprint": fp.name,
        "source": pattern.source,
        "mode": "pads",
        "expected": _smd_expected_record(pattern),
    }
    measured: dict = {"pads": [], "paste": None}
    checks: dict[str, dict] = {}
    copper_pads = _copper_smd_pads(fp)
    groups: dict[str, list[Pad]] = {}
    for p in copper_pads:
        groups.setdefault(p.number, []).append(p)
    duplicated = sorted(
        (
            n
            for n, group in groups.items()
            if len(group) > 1
            and n in declared
            and not isinstance(declared[n], SmdCompoundPadTarget)
        ),
        key=_pad_number_sort_key,
    )
    if duplicated:
        reason = (
            f"copper SMD pad number(s) {', '.join(duplicated)} occur more than once on the "
            "footprint; lands cannot be attributed to pin numbers"
        )
        checks["copper"] = _smd_unassessed_check(reason)
        if pattern.declares_paste:
            checks["stencil"] = _smd_unassessed_check(
                f"paste apertures cannot be attributed: {reason}"
            )
        _smd_numbered_limits_unassessed(checks, pattern, reason)
        return _smd_finalize_numbered(finding, checks, measured)

    layer_sets = [
        {str(layer) for layer in p.layers if str(layer).endswith(".Cu")} for p in copper_pads
    ]
    concrete = [layers for layers in layer_sets if "*.Cu" not in layers]
    if concrete and not set.intersection(*concrete):
        reason = (
            "copper SMD pads are on different copper layers "
            f"({', '.join(sorted(set().union(*layer_sets)))})"
        )
        checks["copper"] = _smd_unassessed_check(reason)
        if pattern.declares_paste:
            checks["stencil"] = _smd_unassessed_check(
                f"paste apertures cannot be attributed: {reason}"
            )
        _smd_numbered_limits_unassessed(checks, pattern, reason)
        return _smd_finalize_numbered(finding, checks, measured)

    by_number = {p.number: p for p in copper_pads}
    order = _smd_numbered_pads_in_order(pattern)
    missing = [number for number, _target in order if number not in by_number]
    extra = sorted(set(groups) - set(declared), key=_pad_number_sort_key)
    copper_mismatched = [f"missing pad {number}" for number in missing]
    copper_mismatched.extend(f"extra pad {number}" for number in extra)
    copper_records: list[dict] = []
    local: dict[str, _SmdLocalPad] = {}
    copper_reasons: dict[str, str] = {}
    for number, target in order:
        pad = by_number.get(number)
        if pad is None:
            continue
        if isinstance(target, SmdCompoundPadTarget):
            from .smd_artwork import artwork_comparison, copper_artwork, declared_copper

            try:
                artwork = copper_artwork(groups[number], fp)
                record, mismatched = artwork_comparison(
                    number,
                    [declared_copper(target.outline)],
                    artwork,
                    stencil=False,
                    tolerance=_SMD_DIM_TOLERANCE_MM,
                )
                local[number] = _smd_compound_frame(number, artwork)
            except ValueError as error:
                record, mismatched = _smd_artwork_unassessed(number, str(error))
                copper_reasons[number] = str(error)
            copper_records.append(record)
            copper_mismatched.extend(mismatched)
            continue
        geometry, pad_reason = _smd_local_pad(pad, fp)
        if geometry is None:
            assert pad_reason is not None
            copper_reasons[number] = pad_reason
            copper_records.append(
                {
                    "pad": number,
                    "status": "unassessed",
                    "reason": pad_reason,
                    "mismatched_fields": [],
                }
            )
            continue
        local[number] = geometry
        record, mismatched = _smd_compare_local(
            geometry,
            target.shape,
            Decimal(str(target.x_mm)),
            Decimal(str(target.y_mm)),
            Decimal(str(target.width_mm)),
            Decimal(str(target.height_mm)),
            f"pad {number}",
        )
        copper_records.append(record)
        copper_mismatched.extend(mismatched)
    measured["pads"] = copper_records
    checks["copper"] = _smd_check_record(copper_mismatched, copper_records, missing, extra)

    if pattern.declares_paste:
        face = _smd_face(fp)
        if not ctx.preset_plots_paste:
            checks["stencil"] = _smd_unassessed_check(
                f"the {ctx.preset_name} preset does not plot solder paste, "
                "so no stencil evidence is supplied"
            )
        elif ctx.board_paste_layer is None:
            checks["stencil"] = _smd_unassessed_check(
                f"board layer table declares no {face}.Paste layer, "
                "so no stencil evidence is supplied"
            )
        else:
            paste_only = _smd_paste_only_pads(fp, face)
            paste_records: list[dict] = []
            paste_mismatched: list[str] = []
            paste_missing: list[str] = []
            for number, target in order:
                aperture_target = pattern.effective_paste(number)
                if aperture_target is None:
                    continue
                pad = by_number.get(number)
                if pad is None:
                    paste_missing.append(number)
                    paste_mismatched.append(f"stencil missing pad {number}")
                    continue
                if isinstance(aperture_target, list) or isinstance(target, SmdCompoundPadTarget):
                    record, mismatched = _smd_window_comparison(
                        number, target, aperture_target, fp, groups[number], paste_only, ctx
                    )
                    paste_records.append(record)
                    paste_mismatched.extend(mismatched)
                    if record.get("window_count") == 0:
                        paste_missing.append(number)
                    continue
                aperture, aperture_reason = _smd_resolve_aperture(
                    pad, local.get(number), copper_reasons.get(number), paste_only, ctx, fp
                )
                if aperture is None and aperture_reason is None:
                    paste_missing.append(number)
                    field = f"stencil pad {number} paste aperture missing"
                    paste_mismatched.append(field)
                    paste_records.append(
                        {
                            "pad": number,
                            "status": "fail",
                            "reason": "no paste aperture on this land",
                            "aperture": None,
                            "mismatched_fields": [field],
                        }
                    )
                    continue
                if aperture is None:
                    assert aperture_reason is not None
                    paste_records.append(
                        {
                            "pad": number,
                            "status": "unassessed",
                            "reason": aperture_reason,
                            "aperture": None,
                            "mismatched_fields": [],
                        }
                    )
                    continue
                paste_shape, px, py, pw, ph = _smd_resolved_paste(aperture_target, target)
                record, mismatched = _smd_compare_local(
                    aperture.geometry,
                    paste_shape,
                    Decimal(str(px)),
                    Decimal(str(py)),
                    Decimal(str(pw)),
                    Decimal(str(ph)),
                    f"stencil pad {number}",
                )
                record["aperture"] = aperture.source
                paste_records.append(record)
                paste_mismatched.extend(mismatched)
            measured["paste"] = paste_records
            checks["stencil"] = _smd_check_record(
                paste_mismatched, paste_records, paste_missing, extra
            )
    _smd_numbered_limit_checks(checks, pattern, local, order, copper_reasons)
    return _smd_finalize_numbered(finding, checks, measured)


def _smd_land_pattern_finding(
    fp: Footprint,
    mpn: str | None,
    pattern: SmdLandPattern | None,
    pattern_error: str | None,
    pcb_mpn: str | None = None,
    *,
    pcb: PCB | None = None,
    preset_plots_paste: bool = True,
    preset_name: str = "",
    declares_limits: bool = False,
) -> dict:
    """Build one per-component SMD land-pattern finding (Issues #10505, #11021, #11122).

    ``mpn`` is always the reviewed ``bom_entries`` part and never comes from
    the board.  ``pcb_mpn`` is the placed footprint's own MPN property, carried
    for references with no assignment so the part still awaiting a drawing is
    named (Issue #10830); it never selects a pattern.  A numbered ``pads``
    declaration is measured pad by pad (Issue #11021), which needs the board
    for its paste-clearance defaults and layer table, and with numbered-form
    ``drawing_limits``/``project_limits`` additionally checks every placed
    land's extents and each adjacent pair's gap against both limit blocks
    (Issue #11162).

    A two-terminal pattern without ``drawing_limits`` is decided by its
    nominals alone, exactly as before Issue #11122.  With limits, three results
    are kept apart: the nominal drawing fit (the manufacturer's recommended CAD
    geometry) still runs, but a limited dimension is decided by the placed
    artwork's fit inside its limit instead; and with a ``fab_edge_allowance_mm``
    a finished-copper result is added as the engineer's conditional sensitivity
    calculation, since the allowance is a board-order assumption until the
    supplier accepts it and never replaces the artwork result.  Issue #11274
    adds ``edge_budget``, the per-edge budget the artwork margins themselves
    support, derived from the artwork result whether or not an allowance is
    declared; it never changes the finding's status.
    """
    from ..spec.schema import SmdDrawingLimits

    if pattern is not None and pattern.pads is not None:
        return _smd_numbered_pads_finding(
            fp, pattern, mpn, pcb_mpn, _smd_paste_context(fp, pcb, preset_plots_paste, preset_name)
        )

    measured, raw, geom_error = _measure_two_terminal_smd_copper(fp)
    expected = _smd_expected_record(pattern) if pattern is not None else None
    source = pattern.source if pattern is not None else None
    mpn_source = _smd_mpn_source(mpn, pcb_mpn)

    if pattern is None or geom_error is not None or raw is None:
        reasons = [r for r in (pattern_error, geom_error) if r]
        unassessed: dict = {
            "reference": fp.reference,
            "mpn": mpn,
            "pcb_mpn": pcb_mpn,
            "mpn_source": mpn_source,
            "footprint": fp.name,
            "source": source,
            "expected": expected,
            "measured": measured,
            "mismatched_fields": [],
            "status": "unassessed",
            "reason": "; ".join(reasons) if reasons else "unassessed",
        }
        if declares_limits or (pattern is not None and pattern.drawing_limits is not None):
            unassessed["edge_budget"] = _smd_edge_budget(
                {"status": "unassessed", "reason": unassessed["reason"], "features": []}
            )
        return unassessed

    expected_depth = Decimal(str(pattern.pad_depth_mm))
    expected_width = Decimal(str(pattern.pad_width_mm))
    expected_pitch = pattern.resolved_pitch_decimal_mm()
    expected_outer = pattern.resolved_outer_span_decimal_mm()
    limits = pattern.drawing_limits
    assert limits is None or isinstance(limits, SmdDrawingLimits)  # validated two-terminal form

    mismatched: list[str] = []
    nominal_mismatched: list[str] = []
    for pad_rec in raw["pads"]:
        pad_id = pad_rec["pad"]
        if pad_rec["shape"] != pattern.pad_shape:
            mismatched.append(f"pad {pad_id} shape")
        for key, nominal_value, limited in (
            ("depth_mm", expected_depth, limits is not None and limits.pad_depth is not None),
            ("width_mm", expected_width, limits is not None and limits.pad_width is not None),
        ):
            if not _dim_matches(pad_rec[key], nominal_value):
                entry = f"pad {pad_id} {key}"
                nominal_mismatched.append(entry)
                if not limited:
                    mismatched.append(entry)
    if not _dim_matches(raw["pitch_mm"], expected_pitch):
        nominal_mismatched.append("pitch_mm")
        if limits is None or limits.inner_gap is None:
            mismatched.append("pitch_mm")
    if not _dim_matches(raw["outer_span_mm"], expected_outer):
        nominal_mismatched.append("outer_span_mm")
        if limits is None or limits.outer_span is None:
            mismatched.append("outer_span_mm")

    artwork: dict | None = None
    finished: dict | None = None
    if limits is not None:
        features = _smd_measured_features(raw)
        artwork = _smd_limit_check(features, limits)
        mismatched += [
            f"{record['feature']} (artwork)"
            for record in artwork["features"]
            if record["status"] == "fail"
        ]
        allowance = pattern.fab_edge_allowance_mm
        if allowance is not None:
            finished = _smd_limit_check(
                features,
                limits,
                band=2 * Decimal(str(allowance)),
                conditional=True,
                edge_allowance_mm=allowance,
                edge_allowance_source=pattern.fab_edge_allowance_source,
            )
            mismatched += [
                f"{record['feature']} (finished)"
                for record in finished["features"]
                if record["status"] == "fail"
            ]

    finding: dict = {
        "reference": fp.reference,
        "mpn": mpn,
        "pcb_mpn": pcb_mpn,
        "mpn_source": mpn_source,
        "footprint": fp.name,
        "source": source,
        "expected": expected,
        "measured": measured,
        "mismatched_fields": mismatched,
        "status": "fail" if mismatched else "pass",
    }
    if artwork is not None:
        finding["nominal"] = {
            "status": "fail" if nominal_mismatched else "pass",
            "mismatched_fields": nominal_mismatched,
        }
        finding["artwork"] = artwork
        finding["edge_budget"] = _smd_edge_budget(artwork)
    if finished is not None:
        finding["finished"] = finished
    return finding


def _format_measured_smd(measured: dict | None) -> str:
    """Format measured copper geometry for one-line details output."""
    if measured is None:
        return "measured geometry unavailable"
    fmt = f".{_SMD_DIM_DECIMALS}f"
    pad_bits = ", ".join(
        f"pad {p['pad']} {p['shape']} {p['depth_mm']:{fmt}} x {p['width_mm']:{fmt}} mm"
        for p in measured["pads"]
    )
    return (
        f"{pad_bits}, pitch {measured['pitch_mm']:{fmt}} mm, "
        f"outer span {measured['outer_span_mm']:{fmt}} mm"
    )


def _smd_finding_tag(f: dict) -> str:
    """``REF [MPN]``, ``REF [pcb MPN X]`` for an unassigned reference, or bare ``REF``."""
    mpn = f.get("mpn")
    if mpn:
        return f"{f['reference']} [{mpn}]"
    pcb_mpn = f.get("pcb_mpn")
    if pcb_mpn:
        return f"{f['reference']} [pcb MPN {pcb_mpn}]"
    return f"{f['reference']}"


def _format_smd_pad_records(
    records: list[dict], label: str, *, skip_unassessed: bool = False
) -> list[str]:
    """Deviation phrases for every mismatched or unassessed pad record of one check."""
    phrases: list[str] = []
    for record in records:
        prefix = f"{label} {record['pad']}"
        if record["status"] == "unassessed":
            if not skip_unassessed:
                phrases.append(f"{prefix} unassessed: {record['reason']}")
            continue
        if record["status"] != "fail":
            continue
        if "area_mm2" in record:
            count = (
                f"window count {record['window_count']}, expected {record['expected_window_count']}, "
                if "window_count" in record
                else ""
            )
            phrases.append(
                f"{prefix}: {count}area {record['area_mm2']:.4f} mm², "
                f"missing {record['missing_area_mm2']:.4f} mm², extra {record['extra_area_mm2']:.4f} mm²"
            )
            continue
        if record.get("aperture", "pad") is None:
            phrases.append(f"{prefix} has no paste aperture")
            continue
        bits = []
        if f"{prefix} shape" in record["mismatched_fields"]:
            bits.append(f"shape {record['shape']}")
        for key in ("x_mm", "y_mm", "width_mm", "height_mm"):
            if f"{prefix} {key}" in record["mismatched_fields"]:
                bits.append(f"{key} {record[key]:.4f} (d{key} {record['d' + key]:+.4f} mm)")
        phrases.append(f"{prefix}: " + ", ".join(bits))
    if len(phrases) > _SMD_DETAIL_PAD_LIMIT:
        phrases = phrases[:_SMD_DETAIL_PAD_LIMIT] + [
            f"(and {len(phrases) - _SMD_DETAIL_PAD_LIMIT} more pad records in data.components)"
        ]
    return phrases


def _format_smd_numbered_limit_checks(f: dict) -> list[str]:
    """The Issue #11162 segments of a numbered ``details`` line, each limit origin kept apart.

    The artwork fit comes first and, only with an allowance, the conditional
    finished-copper fit after it; within each, the manufacturer's drawing
    limits and the project's own limits are reported separately so a drawing
    maximum and a project minimum on one dimension never read as one result.
    """
    parts: list[str] = []
    for stage in _SMD_NUMBERED_LIMIT_CHECKS:
        check = f["checks"].get(stage)
        if check is None:
            continue
        if check["status"] == "unassessed":
            parts.append(f"{stage} within declared limits unassessed: {check['reason']}")
            continue
        head = "artwork"
        if stage == "finished":
            head = (
                f"finished copper (conditional on +/-{check['edge_allowance_mm']:.4f} mm "
                f"per edge per '{check['edge_allowance_source']}')"
            )
        for origin, label in (
            ("drawing", "within drawing limits"),
            ("project", "within project limits"),
        ):
            records = [record for record in check["features"] if record["origin"] == origin]
            if not records:
                continue
            if origin == "project":
                label += f" (per '{records[0]['source']}')"
            status = "fail" if any(record["status"] == "fail" for record in records) else "pass"
            parts.append(
                _format_smd_limit_check({"status": status, "features": records}, f"{head} {label}")
            )
    return parts


def _format_smd_numbered_pads_finding(f: dict) -> str:
    """One ``details`` line for a numbered multi-pad finding, naming its evidence coverage."""
    src = f" per '{f['source']}'" if f.get("source") else ""
    coverage = ", ".join(f["coverage"]) if f["coverage"] else "none"
    parts = [f"coverage: {coverage}"]
    for name in _SMD_PASTE_CHECKS:
        check = f["checks"].get(name)
        if check is None:
            continue
        if check["status"] == "unassessed":
            parts.append(f"{name} unassessed: {check['reason']}")
        else:
            parts.append(f"{name} {check['status']}")
    # The derived per-edge budget precedes the limit checks it is computed from.
    limit_parts = _format_smd_numbered_limit_checks(f)
    budget = _format_smd_edge_budget(f)
    if budget is not None:
        limit_parts.insert(0, budget)
    if f["status"] == "pass":
        matched = sum(record["status"] == "pass" for record in f["measured"]["pads"])
        return f"{_smd_finding_tag(f)}: pass{src}; " + "; ".join(
            parts + limit_parts + [f"{matched} numbered pad(s) match"]
        )
    if f["status"] == "fail":
        parts.insert(1, f"mismatches: {', '.join(f['mismatched_fields'])}")
    for name, key, label in (("copper", "pads", "pad"), ("stencil", "paste", "stencil pad")):
        check = f["checks"].get(name)
        if check is None or f["measured"].get(key) is None:
            continue
        parts.extend(
            _format_smd_pad_records(
                f["measured"][key], label, skip_unassessed=check["status"] == "unassessed"
            )
        )
    parts.extend(limit_parts)
    return f"{_smd_finding_tag(f)}: {f['status']}{src}; " + "; ".join(parts)


def _format_smd_land_pattern_finding(f: dict) -> str:
    """One ``details`` line per component carrying full evidence."""
    if f.get("mode") == "pads":
        return _format_smd_numbered_pads_finding(f)
    tag = _smd_finding_tag(f)
    if f["status"] == "unassessed":
        measured_text = (
            f" (measured: {_format_measured_smd(f['measured'])})"
            if f.get("measured") is not None
            else ""
        )
        line = f"{tag}: unassessed: {f['reason']}{measured_text}"
        budget = f.get("edge_budget")
        if budget is None:
            return line
        # The budget is withheld for the finding's own reason; say so without repeating it.
        if budget["status"] == "unassessed" and budget["reason"] == f["reason"]:
            return f"{line}; edge budget unassessed: same reason"
        return f"{line}; {_format_smd_edge_budget(f)}"

    exp = f["expected"]
    fmt = f".{_SMD_DIM_DECIMALS}f"
    src = f" per '{f['source']}'" if f.get("source") else ""
    verdict = (
        f"fail (mismatches: {', '.join(f['mismatched_fields'])})"
        if f["status"] == "fail"
        else "pass"
    )
    line = (
        f"{tag}: {verdict}{src}; "
        f"expected {exp['pad_shape']} {exp['pad_depth_mm']:{fmt}} x {exp['pad_width_mm']:{fmt}} mm, "
        f"pitch {exp['pitch_mm']:{fmt}} mm, outer span {exp['outer_span_mm']:{fmt}} mm; "
        f"measured {_format_measured_smd(f['measured'])}"
    )
    if "artwork" not in f:
        return line
    return line + "; " + "; ".join(_format_smd_limit_checks(f))


def _format_smd_limit_phrase(record: dict) -> str:
    """``<feature> <span> mm vs <op> <limit> mm, margin <signed> mm`` for one limit record."""
    span = (
        f"{record['min_mm']:.4f}-{record['max_mm']:.4f}"
        if record["min_mm"] != record["max_mm"]
        else f"{record['value_mm']:.4f}"
    )
    op = ">=" if record["bound"] == "min" else "<="
    return (
        f"{record['feature']} {span} mm vs {op} {record['limit_mm']:.4f} mm, "
        f"margin {record['margin_mm']:+.4f} mm"
    )


def _format_smd_limit_check(check: dict, label: str) -> str:
    """One ``details`` segment for an artwork or finished-copper limit check."""
    failed = [record for record in check["features"] if record["status"] == "fail"]
    if failed:
        evidence = "; ".join(_format_smd_limit_phrase(record) for record in failed)
    else:
        worst = min(check["features"], key=lambda record: record["margin_mm"])
        evidence = f"worst {_format_smd_limit_phrase(worst)}"
    return f"{label}: {check['status']} ({evidence})"


def _format_smd_budget_bound(entry: dict) -> str:
    """``<feature> <op> <limit> mm`` for one ``limiting``/``failed`` entry, with its origin if numbered."""
    op = ">=" if entry["bound"] == "min" else "<="
    origin = f" ({entry['origin']})" if "origin" in entry else ""
    return f"{entry['feature']} {op} {entry['limit_mm']:.4f} mm{origin}"


def _format_smd_edge_budget(f: dict) -> str | None:
    """The Issue #11274 ``details`` segment of a finding that declares limits; ``None`` otherwise.

    The budget is called a derived design budget in the same breath as its
    value so the line never reads as a fabricator capability.
    """
    budget = f.get("edge_budget")
    if budget is None:
        return None
    if budget["status"] == "unassessed":
        return f"edge budget unassessed: {budget['reason']}"
    if budget["status"] == "fail":
        failed = ", ".join(_format_smd_budget_bound(entry) for entry in budget["failed"])
        return f"edge budget: none (nominal artwork outside its declared limits: {failed})"
    limiting = ", ".join(_format_smd_budget_bound(entry) for entry in budget["limiting"])
    return (
        f"edge budget: <= {_format_smd_edge_budget_mm(budget['max_edge_allowance_mm'])} mm "
        f"per edge ({_SMD_EDGE_BUDGET_NOTE}) limited by {limiting}"
    )


def _format_smd_edge_budget_mm(value: float) -> str:
    """The budget exactly as the JSON record publishes it, so the text can be copied too.

    Four decimals (the other ``details`` figures) would round a budget such as
    0.012577 mm up to 0.0126 mm, which the finished check rejects.
    """
    return f"{value:.{_SMD_LIMIT_DECIMALS}f}"


def _smd_governing_first(findings: list[dict], board: dict | None) -> list[dict]:
    """*findings* with the sites that set the board edge budget (or withhold it) first, order kept."""
    if not isinstance(board, dict):
        return findings
    governing = {
        *board.get("limiting_references", ()),
        *board.get("failed_references", ()),
        *board.get("unassessed_references", ()),
    }
    return [f for f in findings if f["reference"] in governing] + [
        f for f in findings if f["reference"] not in governing
    ]


def smd_edge_budget_report_lines(data: dict | None, *, sites: bool = True) -> list[str]:
    """Human-readable lines for the Issue #11274 edge budget of an ``assembly_smd_land_pattern`` result.

    ``kct export`` prints a check's ``details`` only when it is not ``OK``, and
    a board that passes is exactly where the engineer needs the budget to quote
    a tolerance.  The first line is the board budget; with *sites*, one line
    per finding that declares limits follows.  Empty when the result carries no
    ``edge_budget``, so reports without design limits are unchanged.
    """
    board = (data or {}).get("edge_budget")
    if not isinstance(board, dict) or board.get("basis") != _SMD_EDGE_BUDGET_BASIS:
        return []
    if board["max_edge_allowance_mm"] is not None:
        head = (
            f"board edge budget: <= {_format_smd_edge_budget_mm(board['max_edge_allowance_mm'])} "
            f"mm per edge ({_SMD_EDGE_BUDGET_NOTE}) limited by "
            f"{', '.join(board['limiting_references'])}"
        )
    else:
        why = [
            f"{label}: {', '.join(refs)}"
            for label, refs in (
                ("nominal artwork outside its declared limits", board["failed_references"]),
                ("unassessed", board["unassessed_references"]),
            )
            if refs
        ]
        head = f"board edge budget: none ({'; '.join(why)})"
    lines = [head]
    if not sites:
        return lines
    limited = [f for f in (data or {}).get("components", []) if "edge_budget" in f]
    limited.sort(key=_smd_finding_sort_key)
    # Abbreviation never hides the sites that set (or withhold) the board figure.
    limited = _smd_governing_first(limited, board)
    for f in limited[:_SMD_EDGE_BUDGET_SITE_LINES]:
        lines.append(f"{_smd_finding_tag(f)}: {_format_smd_edge_budget(f)}")
    if len(limited) > _SMD_EDGE_BUDGET_SITE_LINES:
        lines.append(
            f"(and {len(limited) - _SMD_EDGE_BUDGET_SITE_LINES} more sites in data.components)"
        )
    return lines


def _format_smd_limit_checks(f: dict) -> list[str]:
    """The Issue #11122 segments of a two-terminal ``details`` line, in report order.

    The three results stay distinct: the manufacturer's recommended CAD geometry
    (nominal fit, then the artwork against the drawing's limits) and the
    engineer's conditional finished-copper calculation.  The derived per-edge
    budget (Issue #11274) leads them, as a property of the measured artwork.
    """
    nominal = f["nominal"]
    nominal_fit = f"nominal drawing fit: {nominal['status']}"
    if nominal["mismatched_fields"]:
        nominal_fit += f" ({', '.join(nominal['mismatched_fields'])})"
    parts = [nominal_fit, _format_smd_limit_check(f["artwork"], "artwork within drawing limits")]
    finished = f.get("finished")
    if finished is not None:
        parts.append(
            _format_smd_limit_check(
                finished,
                f"finished copper (conditional on +/-{finished['edge_allowance_mm']:.4f} mm "
                f"per edge per '{finished['edge_allowance_source']}')",
            )
        )
    budget = _format_smd_edge_budget(f)
    if budget is not None:
        parts.insert(0, budget)
    return parts


def _smd_finding_sort_key(f: dict) -> tuple[int, tuple]:
    """Failures first, then unassessed, then passes; reference order within."""
    order = {"fail": 0, "unassessed": 1, "pass": 2}
    return (order.get(f["status"], 3), _ref_sort_key(f["reference"]))


# ---------------------------------------------------------------------------
# Assembly package/pitch parsing (Issue #7204)
# ---------------------------------------------------------------------------

# KiCad chip lib ids carry imperial and metric codes: ``R_0402_1005Metric``.
# The imperial code is 4-6 digits so ``R_008004_0201Metric`` (008004) parses.
_CHIP_METRIC_RE = re.compile(r"_(\d{4,6})_(\d{4})Metric", re.IGNORECASE)
# Pitch token in KiCad lib ids: ``LQFP-48_7x7mm_P0.5mm``.
_PITCH_RE = re.compile(r"_P(\d+(?:\.\d+)?)mm", re.IGNORECASE)
# BGA-style packages: BGA, WLCSP and bare CSP tokens (``CSP-BGA``).  LFCSP is a
# leadframe (QFN-like) package, so a CSP preceded by a letter does not match.
_BGA_RE = re.compile(r"BGA|WLCSP|(?<![A-Za-z])CSP", re.IGNORECASE)

# Imperial chip code -> body length in mm (the leading digits of the metric
# code: 0402 imperial == 1005 metric == 1.0 mm long).
_IMPERIAL_CHIP_LENGTH_MM = {
    "01005": 0.4,
    "0201": 0.6,
    "0402": 1.0,
    "0603": 1.6,
    "0805": 2.0,
    "1206": 3.2,
    "1210": 3.2,
    "2010": 5.0,
    "2512": 6.3,
}
_PITCH_EPS = 1e-6
# Pitch comparisons allow 0.01 mm: lib-id pitches are nominal metric values
# and some fabs quote limits in mil (FlashPCB's "20 mil" = 0.508 mm is meant
# to admit 0.5 mm-pitch QFPs), so a sub-0.01 mm gap is a unit-rounding
# artefact, not a capability difference.
_PITCH_TOLERANCE_MM = 0.01


@dataclass(frozen=True)
class _AssemblyRequirement:
    """One placement constraint a CPL part puts on the assembly service."""

    reference: str
    kind: Literal["package", "ic_pitch", "bga_pitch"]
    value: float  # chip body length (package) or pitch, in mm
    label: str  # e.g. "0201" or "0.35 mm"
    measured: bool = False  # pitch measured from pads, not read from lib id

    def fits(self, tier: AssemblyCapabilities) -> bool:
        if self.kind == "package":
            if not tier.min_package:
                return True
            min_len = _IMPERIAL_CHIP_LENGTH_MM.get(tier.min_package)
            return min_len is None or self.value >= min_len - _PITCH_EPS
        if self.kind == "bga_pitch":
            return (
                bool(tier.supports_bga)
                and self.value >= tier.min_bga_pitch_mm - _PITCH_TOLERANCE_MM
            )
        return self.value >= tier.min_component_pitch_mm - _PITCH_TOLERANCE_MM

    def describe(self) -> str:
        what = {"package": "package", "ic_pitch": "pin pitch", "bga_pitch": "BGA pitch"}
        text = f"{self.reference} {what[self.kind]} {self.label}"
        return text + " (measured)" if self.measured else text


def _measured_pitch_mm(pads) -> float | None:
    """Minimum centre spacing between same-size copper SMD pads.

    Fallback for lib ids without a ``_P<pitch>mm`` token.  Stacked/coincident
    pads (< 0.05 mm apart) and paste-only apertures are ignored.  Returns
    ``None`` for parts with fewer than 4 such pads (chips, SOT-23).
    """
    copper = [
        p
        for p in pads
        if getattr(p, "type", "") == "smd"
        and any(str(layer).endswith(".Cu") for layer in (getattr(p, "layers", None) or ()))
    ]
    if len(copper) < 4:
        return None
    best: float | None = None
    for i, a in enumerate(copper):
        for b in copper[i + 1 :]:
            if (round(a.size[0], 3), round(a.size[1], 3)) != (
                round(b.size[0], 3),
                round(b.size[1], 3),
            ) and (round(a.size[0], 3), round(a.size[1], 3)) != (
                round(b.size[1], 3),
                round(b.size[0], 3),
            ):
                continue
            d = ((a.position[0] - b.position[0]) ** 2 + (a.position[1] - b.position[1]) ** 2) ** 0.5
            if d < 0.05:
                continue
            if best is None or d < best:
                best = d
    return best


def _requirements_for_footprint(reference: str, lib_id: str, pads) -> list[_AssemblyRequirement]:
    """Derive package/pitch requirements from a footprint's lib id (or pads)."""
    reqs: list[_AssemblyRequirement] = []
    fp_name = lib_id.split(":", 1)[-1]
    chip = _CHIP_METRIC_RE.search(fp_name)
    if chip:
        imperial, metric = chip.group(1), chip.group(2)
        reqs.append(_AssemblyRequirement(reference, "package", int(metric[:2]) / 10.0, imperial))
        return reqs

    is_bga = bool(_BGA_RE.search(fp_name))
    # The "minimum IC pin spacing" limit is about ICs: connector libraries
    # (FFC/FPC, headers) are not judged against it.
    is_connector = lib_id.lower().startswith("connector")
    if is_connector and not is_bga:
        return reqs
    kind: Literal["ic_pitch", "bga_pitch"] = "bga_pitch" if is_bga else "ic_pitch"
    pitch_match = _PITCH_RE.search(fp_name)
    if pitch_match:
        pitch = float(pitch_match.group(1))
        reqs.append(_AssemblyRequirement(reference, kind, pitch, f"{pitch:g} mm"))
        return reqs
    measured = _measured_pitch_mm(pads)
    if measured is not None:
        reqs.append(
            _AssemblyRequirement(reference, kind, measured, f"{measured:.2f} mm", measured=True)
        )
    return reqs


@dataclass
class PreflightConfig:
    """Configuration for which pre-flight checks to run."""

    skip_all: bool = False
    skip_drc: bool = False
    skip_erc: bool = False

    # When True, disables the connectivity safety floor -- the hard abort on
    # net shorts / connectivity errors read from a pre-existing DRC report
    # that fires even when ``skip_all`` is set.  This is an explicit escape
    # hatch for extraordinary, known-safe workarounds; it should almost never
    # be used because shipping a shorted board is not safe.  See
    # ``ManufacturingPackage._check_drc_safety_floor``.
    skip_drc_floor: bool = False

    # Paths to pre-existing report files (avoids re-running kicad-cli)
    drc_report_path: str | Path | None = None
    erc_report_path: str | Path | None = None

    # When True, a DRC/ERC report recorded for a different PCB/schematic is a
    # FAIL instead of a WARN (issue #7091).  ``ManufacturingPackage`` sets this
    # from ``strict_preflight`` so strict exports never ship on a verdict that
    # was computed for another board.
    strict_report_source: bool = False

    # PCBA service tier the package/pitch limits are judged against (Issue
    # #7204): ``"auto"`` (default) judges against the fab's cheapest tier and
    # reports the cheapest tier the board fits; a tier name (``"economic"``,
    # ``"standard"``; matched case-insensitively against the tier's leading
    # word) judges against that tier.  Fabs without published tiers ignore it.
    assembly_tier: str = "auto"

    # Boards ordered, for the ``bom_lcsc_stock`` check (Issue #8121): each
    # assigned part needs enough stock for the fitted quantity and the catalog
    # purchase minimum. Defaults to JLCPCB's minimum PCBA order.
    order_boards: int = 5

    # LCSC catalog ids the operator holds in their own parts inventory
    # (Issue #8807).  Upper-case; excluded from the stock shortfall verdict and
    # listed as "held in operator inventory, not stock-verified".  Explicit
    # only: never inferred.
    inventory_covered: frozenset[str] = frozenset()


def parse_inventory_covered(raw: str | Iterable[str] | None) -> frozenset[str]:
    """Parse ``--inventory-covered`` ids: comma-separated, upper-cased, blanks dropped."""
    if raw is None:
        return frozenset()
    parts = (
        raw.split(",") if isinstance(raw, str) else [p for chunk in raw for p in chunk.split(",")]
    )
    return frozenset(p.strip().upper() for p in parts if p.strip())


def _describe_stock_record(rec: dict, fitted: int, needed: int) -> str:
    if rec.get("verified"):
        when = "live"
    else:
        age = rec.get("age_days")
        when = f"unverified {rec.get('source', 'unknown')}" + (
            f", {age}d old" if age is not None else ""
        )
    demand = f"needs {needed}"
    if needed > fitted:
        demand += f" (catalog minimum, {fitted} fitted)"
    return f"{demand}, stock {rec['stock']} ({when})"


# Where the ``bom_lcsc_stock`` lookups reached on the generating host
# (issue #10386).  Every assigned LCSC number is searched in the parts cache
# and then, when the cache does not settle it, in the offline catalog;
# ``data["sources"]`` folds those per-number outcomes into one state per
# source.  That lets a reader of recorded evidence tell a host that could
# not check -- no catalog file, or one it could not read -- from a catalog
# that was searched and does not list the part.
LOOKUP_SOURCE_CACHE = "parts_cache"
LOOKUP_SOURCE_CATALOG = "offline_catalog"

# Fold order: the first state a run contains wins, so a query that failed is
# never summarised as a search that found nothing.
_LOOKUP_STATE_ORDER: dict[str, tuple[str, ...]] = {
    LOOKUP_SOURCE_CACHE: ("unreadable", "hit", "miss", "not_consulted"),
    LOOKUP_SOURCE_CATALOG: ("unreadable", "hit", "missing", "miss", "not_consulted"),
}

_LOOKUP_SOURCE_LABEL = {
    LOOKUP_SOURCE_CACHE: "parts cache",
    LOOKUP_SOURCE_CATALOG: "offline catalog",
}

_LOOKUP_STATE_TEXT = {
    "hit": "searched, match found",
    "miss": "searched, no matching row",
    "missing": "not available on the generating host (no catalog file)",
    "unreadable": "could not be read on the generating host",
    "not_consulted": "not consulted",
}


def summarize_lookup_states(source: str, states: Iterable[str]) -> str:
    """Fold the per-number lookup states of one source into the run's state."""
    seen = set(states)
    return next((s for s in _LOOKUP_STATE_ORDER[source] if s in seen), "not_consulted")


def describe_lookup_sources(sources: object) -> str:
    """Render a recorded ``sources`` block; empty when nothing was recorded.

    ``data["sources"]`` is absent from bundles recorded before issue #10386
    and from runs that assigned no LCSC number; those make no claim here.
    """
    if not isinstance(sources, dict):
        return ""
    described = []
    for key, label in _LOOKUP_SOURCE_LABEL.items():
        if key in sources:
            state = str(sources[key])
            described.append(f"{label} {_LOOKUP_STATE_TEXT.get(state, state)}")
    return "; ".join(described)


def evaluate_lcsc_stock(
    data: dict, boards: int, covered: frozenset[str], strict: bool
) -> PreflightResult:
    """Judge recorded per-part stock observations (Issue #8807).

    The one verdict function behind both ``kct export``/``readiness --generate``
    (via ``_check_bom_lcsc_stock``) and ``readiness --verify`` (which re-runs it
    on the manifest's recorded ``data``), so a shortfall reads identically in
    both.  ``data`` holds ``parts`` (resolved LCSC ids with ``refs``,
    ``per_board``, ``min_order`` (absent in older manifests), ``stock``,
    ``verified``, ``source``, ``age_days``) and
    ``unresolved`` (ids in neither the cache nor the catalog).  When it also
    holds ``sources`` (issue #10386), "Stock not verified" says what became
    of the lookups the producer made; without it the message is unchanged.
    """
    name = "bom_lcsc_stock"
    boards = max(1, int(boards))
    parts = sorted(data.get("parts", []), key=lambda r: r["lcsc"])
    unresolved = sorted(data.get("unresolved", []))
    covered = frozenset(c.upper() for c in covered)
    in_bom = {r["lcsc"] for r in parts} | set(unresolved)

    live_short: list[str] = []
    soft_short: list[str] = []
    held: list[str] = []
    not_short: list[str] = []
    for rec in parts:
        fitted = int(rec["per_board"]) * boards
        needed = max(fitted, rec.get("min_order") or 1)
        is_short = rec["stock"] < needed
        if rec["lcsc"] in covered:
            if is_short:
                held.append(rec["lcsc"])
            else:
                not_short.append(rec["lcsc"])
            continue
        if not is_short:
            continue
        refs = sorted(rec["refs"])
        shown = ",".join(refs[:3]) + ("..." if len(refs) > 3 else "")
        entry = f"{shown} -> {rec['lcsc']}: {_describe_stock_record(rec, fitted, needed)}"
        (live_short if rec.get("verified") else soft_short).append(entry)
    held.extend(u for u in unresolved if u in covered)
    unused = sorted(covered - in_bom)

    def _fmt(entries: list[str]) -> str:
        suffix = f" (and {len(entries) - 5} more)" if len(entries) > 5 else ""
        return "; ".join(entries[:5]) + suffix

    uncovered_unresolved = [u for u in unresolved if u not in covered]
    notes: list[str] = []
    if uncovered_unresolved and (live_short or soft_short):
        notes.append("stock also unresolved: " + ", ".join(uncovered_unresolved))
    if held:
        notes.append("held in operator inventory, not stock-verified: " + ", ".join(sorted(held)))
    if not_short:
        notes.append(
            "inventory-covered but not short (stale --inventory-covered entry): "
            + ", ".join(sorted(not_short))
        )
    if unused:
        notes.append("inventory-covered but not in the BOM: " + ", ".join(unused))
    note_text = "; ".join(notes)
    stale = bool(not_short or unused)

    def _result(
        status: Literal["OK", "WARN", "FAIL"], message: str, details: str
    ) -> PreflightResult:
        if note_text:
            details = f"{details}; {note_text}" if details else note_text
        return PreflightResult(
            name=name, status=status, message=message, details=details, data=data
        )

    order = f"{boards} board(s)"
    if live_short:
        return _result(
            "FAIL",
            f"{len(live_short)} LCSC part(s) lack live stock for {order}"
            + (f"; {len(soft_short)} more short on unverified stock" if soft_short else ""),
            _fmt(live_short + soft_short),
        )
    if soft_short:
        return _result(
            "FAIL" if strict else "WARN",
            f"{len(soft_short)} LCSC part(s) show insufficient stock for {order} "
            f"on unverified data (stale cache/offline catalog)"
            + (" (strict preflight)" if strict else ""),
            _fmt(soft_short),
        )
    checked = len(parts)
    if uncovered_unresolved:
        looked = describe_lookup_sources(data.get("sources"))
        return _result(
            "FAIL" if strict else "WARN",
            f"Stock not verified: {len(uncovered_unresolved)} assigned LCSC number(s) found in "
            f"neither the parts cache nor the offline catalog"
            + (f"; {checked} other part(s) have recorded stock" if checked else "")
            + (f"; {looked}" if looked else "")
            + (" (strict preflight)" if strict else ""),
            ", ".join(uncovered_unresolved[:10]),
        )
    return _result(
        "WARN" if stale else "OK",
        f"{checked} LCSC part(s) have recorded stock for {order}"
        + (f"; {len(held)} held in operator inventory" if held else ""),
        "",
    )


class PreflightChecker:
    """
    Run pre-flight validation checks before manufacturing export.

    Validates PCB file integrity, schematic availability, board outline,
    component footprints, BOM fields, DRC status, and board dimensions.

    Example::

        checker = PreflightChecker(
            pcb_path="board.kicad_pcb",
            schematic_path="board.kicad_sch",
            manufacturer="jlcpcb",
        )
        results = checker.run_all()
        if checker.has_failures(results):
            print("Cannot proceed with export")
    """

    # Fab *families* whose standard assembly service is SMT-only.
    #
    # Compared against ``self._fab_family`` (NOT the raw ``--mfr`` value):
    # capability tiers such as ``jlcpcb-tier1`` share the parent fab's
    # assembly service and CPL format, so they must inherit the parent's
    # THT policy.  See ``get_fab_family()`` and issue #3497.
    #
    # Currently empty: JLCPCB's assembly capability page lists
    # "(SMT/Thru-hole)" for both its Economic and Standard PCBA tiers
    # (https://jlcpcb.com/capabilities/pcb-assembly-capabilities, fetched
    # 2026-10-18), so JLCPCB CPLs include THT parts (issue #7239).  Add a fab
    # family here to make it auto-exclude THT again.
    _SMT_ONLY_MANUFACTURERS: set[str] = set()

    @classmethod
    def fab_excludes_tht(cls, manufacturer: str) -> bool:
        """True when *manufacturer*'s fab family auto-excludes THT from the CPL.

        Public read of the SMT-only fab-family set, so callers outside
        preflight (e.g. ``kct readiness``) share this single source of truth
        without reaching into the private attribute.  Capability tiers
        resolve to their parent fab family (``jlcpcb-tier1`` -> ``jlcpcb``).
        """
        from ..manufacturers import get_fab_family

        return get_fab_family(manufacturer.lower()) in cls._SMT_ONLY_MANUFACTURERS

    def __init__(
        self,
        pcb_path: str | Path,
        schematic_path: str | Path | None = None,
        manufacturer: str = "jlcpcb",
        output_dir: str | Path | None = None,
        config: PreflightConfig | None = None,
        exclude_tht: bool | None = None,
        bom_source: str = "schematic",
        parts_cache=None,
        parts_catalog=None,
        merge_lcsc: bool = True,
        merge_lcsc_from: str | Path | None = None,
        spec_path: Path | None = None,
        no_spec: bool = False,
    ):
        self.spec_path = spec_path
        self.no_spec = no_spec
        self.pcb_path = Path(pcb_path)
        # LCSC merge source, mirroring AssemblyConfig (issue #8260).
        self._merge_lcsc = merge_lcsc
        self._merge_lcsc_from = Path(merge_lcsc_from) if merge_lcsc_from else None
        self.schematic_path = Path(schematic_path) if schematic_path else None
        self.manufacturer = manufacturer.lower()
        self.output_dir = Path(output_dir) if output_dir else None
        self.config = config or PreflightConfig()
        self._bom_source = bom_source
        # Shared by the CSV merge and the LCSC value and stock checks.
        self._parts_cache = parts_cache
        # Lazy memoisation in _get_parts_cache() overwrites _parts_cache, so
        # "did the caller inject one" must be recorded separately (#10655).
        self._parts_cache_injected = parts_cache is not None
        # Optional injected JlcpartsCatalog (offline fallback for parts the
        # cache does not know, issue #7166).  Default: the catalog file that
        # sits beside an injected parts cache's ``parts.db``, or, with no cache
        # injected, wherever ``get_catalog_path()`` resolves.
        self._parts_catalog = parts_catalog

        # Resolve the fab *family* once.  Export-format concerns (BOM/CPL
        # formatters, THT policy) are properties of the physical fab, not of
        # a capability tier: ``jlcpcb-tier1`` -> ``jlcpcb``.  The CPL writer
        # already resolves the family (``assembly.py`` -> ``get_fab_family``),
        # so preflight must use the same key or its THT predictions desync
        # from the file that actually ships (issue #4591).  DRC limits keep
        # using the *full* manufacturer ID -- see ``_get_manufacturer_limits``.
        try:
            from ..manufacturers import get_fab_family

            self._fab_family = get_fab_family(self.manufacturer)
        except Exception:  # pragma: no cover - defensive; resolver is pure
            self._fab_family = self.manufacturer

        # Determine THT exclusion: explicit override, or default per fab family
        if exclude_tht is not None:
            self._exclude_tht = exclude_tht
        else:
            self._exclude_tht = self._fab_family in self._SMT_ONLY_MANUFACTURERS

        # Lazy-loaded objects
        self._pcb = None
        self._bom = None
        self._assembly_profile_cache: ManufacturerProfile | None = None
        self._assembly_profile_resolved = False

    def run_assembly_fit(self) -> list[PreflightResult]:
        """Check only the board and its assembly fit against the selected order."""
        pcb = self._check_pcb_parseable()
        if pcb.status == "FAIL":
            return [pcb]
        if self._load_project_spec()[0] is None:
            path = self.resolved_spec_path
            message = (
                f"Could not read {path}"
                if path is not None
                else "Assembly fit requires a project spec (.kct) with the fabrication quotation."
            )
            return [pcb, PreflightResult("project_spec", "FAIL", message)]
        return [pcb, *self._assembly_fit_checks()]

    def _assembly_fit_checks(self) -> list[PreflightResult]:
        lead_fit = self._check_assembly_lead_fit()
        results = [lead_fit]
        pitch = self._check_assembly_lead_pitch(lead_fit)
        if pitch is not None:
            results.append(pitch)
        results.append(self._check_assembly_smd_land_pattern())
        results.append(self._check_assembly_mounting_hole_fit())
        return results

    def run_all(self) -> list[PreflightResult]:
        """Run all applicable pre-flight checks.

        Returns:
            List of PreflightResult, one per check.
        """
        if self.config.skip_all:
            return []

        results: list[PreflightResult] = []

        # Always check PCB file first -- most other checks depend on it
        results.append(self._check_pcb_parseable())

        # Schematic check (needed for BOM/CPL)
        results.append(self._check_schematic_exists())

        # Schematic footprint completeness (fail-loud before export).
        # A footprint-less schematic symbol can never be placed/assembled,
        # so this is a hard gate (issue #3866).
        if self.schematic_path and self.schematic_path.exists():
            results.append(self._check_schematic_footprints())

        # Board outline
        if self._pcb is not None:
            results.append(self._check_board_outline_closed())
            results.append(self._check_footprints_present())
            results.append(self._check_board_dimensions())
            results.append(self._check_drill_holes())
            results.extend(self._assembly_fit_checks())
            results.append(self._check_stackup_copper())

        # THT-in-CPL warning
        if self._pcb is not None:
            results.append(self._check_tht_in_cpl())

        # Assembly-capability checks against the fab's PCBA service tier(s)
        # (Issue #7204).  Skipped entirely for PCB-only fabs (no assembly).
        if self._pcb is not None and self._assembly_tiers():
            results.append(self._check_bottom_side_in_cpl())
            results.append(self._check_assembly_package_limits())

        # BOM checks: run if schematic is available OR bom_source is "pcb"/"auto"
        can_load_bom = (
            self.schematic_path and self.schematic_path.exists()
        ) or self._bom_source in ("pcb", "auto")
        if can_load_bom:
            results.append(self._check_bom_fields())
            results.append(self._check_bom_lcsc_values())
            results.append(self._check_bom_lcsc_stock())
            results.append(self._check_bom_footprint_match())
            if self._pcb is not None:
                results.append(self._check_bom_cpl_match())

        # DRC check
        if not self.config.skip_drc:
            results.append(self._check_drc())

        # ERC check
        if not self.config.skip_erc:
            results.append(self._check_erc())

        return results

    @staticmethod
    def has_failures(results: list[PreflightResult]) -> bool:
        """Check if any result is a FAIL."""
        return any(r.status == "FAIL" for r in results)

    @staticmethod
    def has_warnings(results: list[PreflightResult]) -> bool:
        """Check if any result is a WARN."""
        return any(r.status == "WARN" for r in results)

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def _check_pcb_parseable(self) -> PreflightResult:
        """Verify the PCB file exists and can be parsed."""
        if not self.pcb_path.exists():
            return PreflightResult(
                name="pcb_file",
                status="FAIL",
                message=f"PCB file not found: {self.pcb_path}",
            )

        try:
            from ..schema.pcb import PCB

            self._pcb = PCB.load(str(self.pcb_path))
            return PreflightResult(
                name="pcb_file",
                status="OK",
                message="PCB file parsed successfully",
                details=f"Footprints: {self._pcb.footprint_count}",
            )
        except Exception as e:
            return PreflightResult(
                name="pcb_file",
                status="FAIL",
                message=f"PCB file could not be parsed: {e}",
            )

    def _check_schematic_exists(self) -> PreflightResult:
        """Check that the schematic file exists (needed for BOM/CPL).

        When ``bom_source`` is ``"pcb"``, the schematic is not required
        for BOM generation, so a missing schematic is downgraded to an
        informational OK status instead of WARN.
        """
        if self.schematic_path is None:
            # Try auto-detection using shared find_schematic logic
            from kicad_tools.report.utils import find_schematic

            auto_sch = find_schematic(self.pcb_path)
            if auto_sch is not None:
                self.schematic_path = auto_sch
                return PreflightResult(
                    name="schematic_file",
                    status="OK",
                    message=f"Schematic auto-detected: {auto_sch.name}",
                )
            if self._bom_source == "pcb":
                return PreflightResult(
                    name="schematic_file",
                    status="OK",
                    message="No schematic file (BOM sourced from PCB footprints)",
                )
            return PreflightResult(
                name="schematic_file",
                status="WARN",
                message="No schematic file specified or auto-detected; BOM/CPL generation may fail",
            )

        if not self.schematic_path.exists():
            if self._bom_source == "pcb":
                return PreflightResult(
                    name="schematic_file",
                    status="OK",
                    message=f"Schematic not found: {self.schematic_path.name} (BOM sourced from PCB footprints)",
                )
            return PreflightResult(
                name="schematic_file",
                status="WARN",
                message=f"Schematic file not found: {self.schematic_path}",
                details="BOM and CPL generation will be skipped",
            )

        return PreflightResult(
            name="schematic_file",
            status="OK",
            message=f"Schematic file found: {self.schematic_path.name}",
        )

    def _check_schematic_footprints(self) -> PreflightResult:
        """Fail loud when a component is genuinely missing a footprint.

        Walks the schematic hierarchy via the shared
        ``iter_missing_footprint_symbols`` predicate (same power/DNP skip
        rules as ``sch validate``) to find symbols with a blank or ``~``
        schematic Footprint field, then **reconciles each one against the
        routed PCB**.

        Unlike the pure-schematic ``sch validate`` gate (which has no PCB
        to consult), this is an *export* gate running on a routed PCB that
        is about to be manufactured. A blank schematic Footprint field is
        only a real, export-blocking defect when the component will not be
        built — i.e. it is absent from the PCB, or present on the PCB but
        itself missing a footprint. A schematic-blank field whose component
        IS placed on the PCB with a concrete footprint is manufacturable
        and must NOT block export (e.g. generators that build the PCB with
        footprints but never write them back into the schematic — see
        board-05 and #3869). Without this reconciliation, a footprint-less
        symbol could silently drop out of the PCB and its nets never route
        (issue #3866).
        """
        if self.schematic_path is None:
            return PreflightResult(
                name="schematic_footprints",
                status="OK",
                message="No schematic to check for missing footprints",
            )

        try:
            from kicad_tools.cli.sch_footprint_common import (
                iter_missing_footprint_symbols,
            )

            sch_missing = [
                sym for _node, sym, _sch in iter_missing_footprint_symbols(self.schematic_path)
            ]
        except Exception as e:
            return PreflightResult(
                name="schematic_footprints",
                status="WARN",
                message=f"Could not check schematic footprints: {e}",
            )

        if not sch_missing:
            return PreflightResult(
                name="schematic_footprints",
                status="OK",
                message="All schematic symbols have a footprint assigned",
            )

        # Reconcile against the PCB: a schematic-blank footprint is only an
        # export blocker when the component is not actually built. Map each
        # PCB footprint reference to whether it carries a concrete library
        # footprint name.
        pcb_fp_has_name: dict[str, bool] = {}
        if self._pcb is not None:
            for fp in self._pcb.footprints:
                ref = (getattr(fp, "reference", "") or "").strip()
                if not ref:
                    continue
                has_name = bool((getattr(fp, "name", "") or "").strip())
                # A reference appearing more than once is footprinted if any
                # instance carries a name.
                pcb_fp_has_name[ref] = pcb_fp_has_name.get(ref, False) or has_name

        genuinely_missing: list[str] = []
        reconciled: list[str] = []
        for sym in sch_missing:
            ref = (getattr(sym, "reference", "") or "").strip()
            label = ref or (getattr(sym, "lib_id", "") or "")
            if self._pcb is None:
                # No PCB to reconcile against -- fall back to the
                # schematic-only judgement (fail loud).
                genuinely_missing.append(label)
                continue
            if ref and pcb_fp_has_name.get(ref):
                # Placed on the PCB with a footprint -> manufacturable.
                reconciled.append(label)
            else:
                # Absent from the PCB, or on the PCB without a footprint.
                genuinely_missing.append(label)

        if genuinely_missing:
            refs = ", ".join(genuinely_missing[:10])
            suffix = (
                f" (and {len(genuinely_missing) - 10} more)" if len(genuinely_missing) > 10 else ""
            )
            return PreflightResult(
                name="schematic_footprints",
                status="FAIL",
                message=(
                    f"{len(genuinely_missing)} component(s) missing a footprint "
                    "on the PCB (not manufacturable)"
                ),
                details=(
                    f"References: {refs}{suffix}. "
                    "These components are absent from the PCB or placed without "
                    "a footprint. Run "
                    "`kct sch assign-footprints <schematic> --assign-missing` "
                    "to auto-assign standard parts; unknown parts must be "
                    "assigned by hand before export."
                ),
            )

        # Every schematic-blank symbol is placed on the PCB with a
        # footprint -> manufacturable. Surface the reconciliation as OK.
        detail = ""
        if reconciled:
            shown = ", ".join(reconciled[:10])
            suffix = f" (and {len(reconciled) - 10} more)" if len(reconciled) > 10 else ""
            detail = (
                f"{len(reconciled)} symbol(s) have a blank schematic Footprint "
                f"field but are placed on the PCB with a footprint: {shown}{suffix}"
            )
        return PreflightResult(
            name="schematic_footprints",
            status="OK",
            message="All components have a footprint on the PCB",
            details=detail,
        )

    def _check_board_outline_closed(self) -> PreflightResult:
        """Verify the board outline on Edge.Cuts is a closed polygon."""
        if self._pcb is None:
            return PreflightResult(
                name="board_outline",
                status="FAIL",
                message="Cannot check board outline: PCB not loaded",
            )

        outline = self._pcb.get_board_outline()
        if not outline:
            # Distinguish "no Edge.Cuts content" from "content but not extractable"
            edge_cuts_count = sum(
                1
                for item in self._pcb.graphic_items
                if hasattr(item, "layer") and item.layer == "Edge.Cuts"
            )
            if edge_cuts_count > 0:
                message = (
                    f"Edge.Cuts layer has {edge_cuts_count} graphic element(s) "
                    "but no closed board outline could be extracted"
                )
            else:
                message = "No board outline found on Edge.Cuts layer"
            return PreflightResult(
                name="board_outline",
                status="FAIL",
                message=message,
                details="A closed board outline is required for manufacturing",
            )

        # Check if outline is closed (first point ~= last point)
        if len(outline) < 3:
            return PreflightResult(
                name="board_outline",
                status="FAIL",
                message="Board outline has fewer than 3 points",
                details=f"Found {len(outline)} points; a valid outline needs at least 3",
            )

        first = outline[0]
        last = outline[-1]
        closed = self._pcb._points_close(first, last)

        if not closed:
            return PreflightResult(
                name="board_outline",
                status="FAIL",
                message="Board outline is not closed",
                details=(
                    f"Gap between first point ({first[0]:.3f}, {first[1]:.3f}) "
                    f"and last point ({last[0]:.3f}, {last[1]:.3f})"
                ),
            )

        return PreflightResult(
            name="board_outline",
            status="OK",
            message=f"Board outline is closed ({len(outline)} points)",
        )

    def _check_footprints_present(self) -> PreflightResult:
        """Check that all components have footprints."""
        if self._pcb is None:
            return PreflightResult(
                name="footprints",
                status="FAIL",
                message="Cannot check footprints: PCB not loaded",
            )

        count = self._pcb.footprint_count
        if count == 0:
            return PreflightResult(
                name="footprints",
                status="WARN",
                message="No footprints found in PCB",
                details="The board has no placed components",
            )

        # Check for footprints with empty or placeholder footprint names
        missing_name = []
        for fp in self._pcb.footprints:
            if not fp.name or fp.name.strip() == "":
                missing_name.append(fp.reference)

        if missing_name:
            refs = ", ".join(missing_name[:10])
            suffix = f" (and {len(missing_name) - 10} more)" if len(missing_name) > 10 else ""
            return PreflightResult(
                name="footprints",
                status="WARN",
                message=f"{len(missing_name)} footprint(s) missing library footprint name",
                details=f"References: {refs}{suffix}",
            )

        return PreflightResult(
            name="footprints",
            status="OK",
            message=f"All {count} footprints have library footprint names",
        )

    def _check_board_dimensions(self) -> PreflightResult:
        """Check that board dimensions are within manufacturer limits."""
        if self._pcb is None:
            return PreflightResult(
                name="board_dimensions",
                status="FAIL",
                message="Cannot check dimensions: PCB not loaded",
            )

        size = self._board_size_mm()
        if size is None:
            return PreflightResult(
                name="board_dimensions",
                status="WARN",
                message="Cannot determine board dimensions: no outline found",
            )
        width, height = size

        # Get manufacturer limits
        max_w, max_h = self._get_manufacturer_limits()

        details = f"Board size: {width:.2f} x {height:.2f} mm"

        if width > max_w or height > max_h:
            return PreflightResult(
                name="board_dimensions",
                status="FAIL",
                message=f"Board exceeds manufacturer limits ({max_w:.0f} x {max_h:.0f} mm)",
                details=details,
            )

        if width < 5.0 or height < 5.0:
            return PreflightResult(
                name="board_dimensions",
                status="WARN",
                message="Board is very small (< 5 mm on one side)",
                details=details,
            )

        return PreflightResult(
            name="board_dimensions",
            status="OK",
            message=f"Board dimensions within limits ({width:.2f} x {height:.2f} mm)",
        )

    def _board_size_mm(self) -> tuple[float, float] | None:
        """Board outline bounding box (width, height) in mm, or ``None``."""
        if self._pcb is None:
            return None
        try:
            outline = self._pcb.get_board_outline()
        except Exception:
            return None
        if not outline:
            return None
        xs = [p[0] for p in outline]
        ys = [p[1] for p in outline]
        return (max(xs) - min(xs), max(ys) - min(ys))

    def _check_drill_holes(self) -> PreflightResult:
        """Check that the board has drill holes (vias or through-hole pads)."""
        if self._pcb is None:
            return PreflightResult(
                name="drill_holes",
                status="FAIL",
                message="Cannot check drill holes: PCB not loaded",
            )

        via_count = 0
        th_pad_count = 0

        # Count vias
        try:
            vias = list(self._pcb.vias)
            via_count = len(vias)
        except (AttributeError, TypeError):
            pass

        # Count through-hole pads on footprints
        for fp in self._pcb.footprints:
            for pad in fp.pads:
                if pad.type in ("thru_hole", "through_hole"):
                    th_pad_count += 1

        total = via_count + th_pad_count

        if total == 0:
            # A board with no drill holes is unusual but not necessarily wrong
            return PreflightResult(
                name="drill_holes",
                status="WARN",
                message="No drill holes found (no vias or through-hole pads)",
                details="Verify this is an all-SMD design with no mounting holes",
            )

        return PreflightResult(
            name="drill_holes",
            status="OK",
            message=f"Drill holes present ({via_count} vias, {th_pad_count} TH pads)",
        )

    # ------------------------------------------------------------------
    # Through-hole lead fit (Issue #10299)
    # ------------------------------------------------------------------

    @property
    def resolved_spec_path(self) -> Path | None:
        """The explicit or discovered project spec used for assembly checks."""
        from .bom_spec_overlay import find_spec_file

        if self.no_spec:
            return None
        return self.spec_path or find_spec_file(self.pcb_path.parent)

    def _load_project_spec(self) -> tuple[ProjectSpec | None, AssemblySpecErrors]:
        """Use the BOM export's spec selection and retain per-profile errors."""
        from .bom_spec_overlay import load_assembly_spec

        try:
            path = self.resolved_spec_path
            if path is not None:
                return load_assembly_spec(path)
        except (ImportError, OSError, ValueError) as exc:
            logger.warning("Project spec load failed: %s", exc)
        return None, AssemblySpecErrors()

    def _assembly_assignments(
        self,
    ) -> tuple[ProjectSpec | None, AssemblySpecErrors, dict[str, tuple[int, BOMEntry]]]:
        """The export's selected spec with its retained errors and per-reference assignments."""
        spec, spec_errors = self._load_project_spec()
        entries: dict[str, tuple[int, BOMEntry]] = {}
        if spec is not None:
            for row, assignment in enumerate(spec.bom_entries or []):
                for ref in expand_ref_range(assignment.ref):
                    entries[ref] = (row, assignment)
        return spec, spec_errors, entries

    def _finished_hole_order(self, spec: ProjectSpec | None) -> _FinishedHoleOrder:
        """The spec's finished-hole tolerance and guarantees when its fab is this export's."""
        not_declared = _FinishedHoleOrder(
            lower_mm=None,
            upper_mm=None,
            source=None,
            fab_mismatch=None,
            guarantees=(),
        )
        if spec is None or spec.requirements is None or spec.requirements.manufacturing is None:
            return not_declared
        mfg = spec.requirements.manufacturing
        from ..manufacturers import get_fab_family

        if mfg.target_fab and get_fab_family(mfg.target_fab) != self._fab_family:
            mismatch = (
                f"no applicable tolerance for {self.manufacturer} (spec targets {mfg.target_fab})"
            )
            return replace(
                not_declared,
                fab_mismatch=mismatch,
                position=mfg.hole_position_tolerance,
                pitch_scope_error=mismatch
                if mfg.hole_to_hole_pitch_tolerance_mm is not None
                else None,
            )
        # An order-specific guarantee is only the issuing fabricator's: with no
        # target_fab there is no fab to bind it to, so only the general
        # tolerance applies.
        return replace(
            not_declared,
            slot_tolerance=mfg.finished_slot_tolerance,
            thickness_tolerance=mfg.finished_thickness_tolerance,
            position=mfg.hole_position_tolerance,
            position_scope_error=(
                "hole position tolerance requires a target_fab"
                if mfg.hole_position_tolerance is not None and not mfg.target_fab
                else None
            ),
            lower_mm=mfg.finished_hole_tolerance_mm,
            upper_mm=mfg.finished_hole_tolerance_upper_mm,
            source=mfg.finished_hole_tolerance_source,
            guarantees=tuple(mfg.finished_hole_guarantees or ()) if mfg.target_fab else (),
            pitch_tolerance=mfg.hole_to_hole_pitch_tolerance_mm if mfg.target_fab else None,
            pitch_source=mfg.hole_to_hole_pitch_tolerance_source if mfg.target_fab else None,
            pitch_scope_error=(
                "hole-to-hole tolerance requires a target_fab"
                if mfg.hole_to_hole_pitch_tolerance_mm is not None and not mfg.target_fab
                else None
            ),
        )

    def _check_assembly_lead_fit(self) -> PreflightResult:
        """Compare declared maximum lead dimensions with the finished hole.

        Issue #10299: a designer declares *verified* maximum lead
        dimensions for a part assignment (``bom_entries`` ``lead``, or a
        ``pad_leads`` override per pad number) plus the fabricator's lower
        finished-hole tolerance
        (``requirements.manufacturing.finished_hole_tolerance_mm``), and
        this check compares them with the placed footprint's plated
        component holes.  For circular holes it reports the centred
        geometric fit -- nominal margin (finished diameter minus required
        diameter) and, when the tolerance is declared, the margin at
        minimum finish.  A negative margin is a confirmed interference
        and fails preflight.  Missing lead data, an undeclared rectangular slot orientation and an
        unknown tolerance are reported as unassessed, never as a fit;
        one pad's missing data never hides another pad's failure.

        Issue #10473: a pad named by a ``wire_terminations`` declaration
        is assessed by the maximum outside diameter of the prepared wire
        or ferrule end that enters it instead of its part's lead, so a
        wire land needs no ``bom_entries`` MPN.  Sibling pads keep the
        component lead lookup.

        Issue #10812: a pad named by a ``no_lead_pads`` declaration is
        reported distinctly as ``status: "no_lead"`` with its auditable
        source and excluded from ``unassessed``; declarations naming absent
        or non-plated pads, or conflicting with a declared wire termination
        or component lead on the same pad, are not applied and warn.

        Vias (not pads), SMD pads and non-plated holes are excluded.  The
        result describes a centred geometric fit only -- one input to
        reviewing placement and lead-pitch tolerances.
        """
        name = "assembly_lead_fit"
        if self._pcb is None:
            return PreflightResult(
                name=name,
                status="OK",
                message="No PCB loaded; through-hole lead fit not assessed",
                data={"pads": [], "summary": {"pads": 0}},
            )

        spec, spec_errors, entries = self._assembly_assignments()
        order = self._finished_hole_order(spec)
        tolerance_reason = spec_errors.tolerance or order.reason
        if order.fab_mismatch is not None:
            tolerance_reason = order.fab_mismatch
        tolerance_mm = order.lower_mm
        tolerance_source = order.source
        order_thickness_mm = (
            spec.requirements.manufacturing.order_thickness_mm
            if spec is not None
            and spec.requirements is not None
            and spec.requirements.manufacturing is not None
            else None
        )
        board_thickness_mm, board_thickness_source, board_thickness_reason = (
            _resolve_board_thickness_mm(self._pcb, order_thickness_mm)
        )
        thickness_tolerance_reason = (
            order.fab_mismatch
            or spec_errors.thickness_tolerance
            or "no finished board-thickness tolerance declared"
        )
        wires: dict[tuple[str, str], list[tuple[int, WireTermination]]] = {}
        no_lead_decls: dict[tuple[str, str], list[tuple[int, NoLeadPad]]] = {}
        if spec is not None:
            from ..spec.schema import LeadProfile

            for row, termination in enumerate(spec.wire_terminations or []):
                wires.setdefault((termination.ref, termination.pad), []).append((row, termination))
            for row, no_lead_decl in enumerate(spec.no_lead_pads or []):
                for ref in expand_ref_range(
                    no_lead_decl.ref, preserve_spelling=True, allow_groups=False
                ):
                    no_lead_decls.setdefault((ref, no_lead_decl.pad), []).append(
                        (row, no_lead_decl)
                    )

        findings: list[dict] = []
        matched_wires: set[tuple[str, str]] = set()
        matched_no_lead: set[tuple[str, str]] = set()
        no_lead_conflicts: list[str] = []
        for fp in self._pcb.footprints:
            if fp.dnp:
                continue
            for pad in fp.pads:
                # Excludes vias (not pads), SMD pads and np_thru_hole
                # (non-plated) pads by type.
                if pad.type not in ("thru_hole", "through_hole"):
                    continue
                key = (fp.reference, pad.number)
                entry = None
                profile_error = None
                axial_error: str | None = None
                profile: LeadProfile | None = None
                wire: WireTermination | None = None
                no_lead: NoLeadPad | None = None
                declared = wires.get(key)
                declared_no_lead = no_lead_decls.get(key)
                if declared:
                    matched_wires.add(key)
                    # The prepared wire or ferrule end enters a declared pad,
                    # not its part's lead (Issue #10473).
                    row, wire = declared[0]
                    profile_error = spec_errors.wires.get(row)
                    if len(declared) > 1:
                        profile_error = (
                            f"{len(declared)} wire terminations declared for "
                            f"{fp.reference} pad {pad.number}"
                        )
                    elif profile_error is None and wire.diameter_mm is not None:
                        profile = LeadProfile(
                            shape="round",
                            diameter_mm=wire.diameter_mm,
                            source=wire.source or "",
                        )
                    if declared_no_lead:
                        matched_no_lead.add(key)
                        no_lead_conflicts.append(
                            f"{fp.reference} pad {pad.number}: conflicts with declared "
                            "wire termination"
                        )
                else:
                    if fp.reference in entries:
                        row, entry = entries[fp.reference]
                        profile_error = spec_errors.pad_containers.get(
                            row
                        ) or spec_errors.profiles.get((row, pad.number))
                        if profile_error is None:
                            pad_override = (entry.pad_leads or {}).get(pad.number)
                            if pad_override is not None:
                                profile = pad_override
                                axial_error = spec_errors.axial_profiles.get((row, pad.number))
                            else:
                                profile = entry.lead
                                if profile is None:
                                    profile_error = spec_errors.profiles.get((row, None))
                                else:
                                    axial_error = spec_errors.axial_profiles.get((row, None))
                    if declared_no_lead:
                        matched_no_lead.add(key)
                        if profile is not None or profile_error is not None:
                            no_lead_conflicts.append(
                                f"{fp.reference} pad {pad.number}: conflicts with declared "
                                "component lead"
                            )
                        elif len(declared_no_lead) > 1:
                            no_lead_conflicts.append(
                                f"{fp.reference} pad {pad.number}: {len(declared_no_lead)} "
                                "no-lead pad declarations for the same pad"
                            )
                        else:
                            _, no_lead = declared_no_lead[0]
                findings.append(
                    _lead_fit_finding(
                        fp.reference,
                        pad,
                        entry,
                        profile,
                        tolerance_mm,
                        tolerance_source,
                        tolerance_reason,
                        profile_error,
                        wire=wire,
                        slot_tolerance=order.slot_tolerance,
                        slot_tolerance_reason=order.fab_mismatch
                        or spec_errors.slot_tolerance
                        or "no finished plated-slot tolerance declared",
                        no_lead=no_lead,
                        axial_error=axial_error,
                        board_thickness_mm=board_thickness_mm,
                        board_thickness_source=board_thickness_source,
                        board_thickness_reason=board_thickness_reason,
                        thickness_tolerance=order.thickness_tolerance,
                        thickness_tolerance_reason=thickness_tolerance_reason,
                    )
                )

        failed = [f for f in findings if f["status"] == "fail"]
        unassessed = [f for f in findings if f["status"] == "unassessed"]
        no_lead_pads = [f for f in findings if f["status"] == "no_lead"]
        tolerance_unassessed = [
            f
            for f in findings
            if f.get("transverse_status", f["status"]) not in ("unassessed", "no_lead")
            and f["tolerance"]["status"] == "unassessed"
        ]
        reach_failed = [f for f in findings if (f.get("reach") or {}).get("status") == "fail"]
        bore_sweep_failed = [
            f for f in findings if (f.get("bore_sweep") or {}).get("status") == "fail"
        ]
        reach_unassessed = [
            f
            for f in findings
            if (f.get("reach") or {}).get("evidence_declared")
            and f["reach"]["status"] == "unassessed"
        ]
        reach_tolerance_unassessed = [
            f
            for f in findings
            if (f.get("reach") or {}).get("status") in ("pass", "fail")
            and (f["reach"].get("tolerance") or {}).get("status") == "unassessed"
        ]
        bore_sweep_unassessed = [
            f
            for f in findings
            if (f.get("bore_sweep") or {}).get("evidence_declared")
            and f["bore_sweep"]["status"] == "unassessed"
        ]
        unmatched_wires = [
            f"{ref} pad {pad}: no matching plated through-hole pad on PCB"
            for (ref, pad) in wires
            if (ref, pad) not in matched_wires
        ]
        not_applied = [*spec_errors.unattached_wires, *unmatched_wires]
        unmatched_no_lead = [
            f"{ref} pad {pad}: no matching plated through-hole pad on PCB"
            for (ref, pad) in no_lead_decls
            if (ref, pad) not in matched_no_lead
        ]
        no_lead_not_applied = [
            *spec_errors.unattached_no_lead,
            *no_lead_conflicts,
            *unmatched_no_lead,
        ]
        data: dict = {
            "pads": findings,
            "wire_terminations_not_applied": list(not_applied),
            "no_lead_pads_not_applied": list(no_lead_not_applied),
            "summary": {
                "pads": len(findings),
                "failed": len(failed),
                "unassessed": len(unassessed),
                "no_lead": len(no_lead_pads),
                "tolerance_unassessed": len(tolerance_unassessed),
                "reach_failed": len(reach_failed),
                "bore_sweep_failed": len(bore_sweep_failed),
                "reach_unassessed": len(reach_unassessed),
                "reach_tolerance_unassessed": len(reach_tolerance_unassessed),
                "bore_sweep_unassessed": len(bore_sweep_unassessed),
                "finished_hole_tolerance_mm": tolerance_mm,
                "finished_hole_tolerance_source": tolerance_source,
            },
        }

        if not findings and not not_applied and not no_lead_not_applied:
            return PreflightResult(
                name=name,
                status="OK",
                message="No plated through-hole component pads; lead fit not applicable",
                data=data,
            )

        def _refs(fs: list[dict], limit: int = 5) -> str:
            shown = ", ".join(f"{f['reference']} pad {f['pad']}" for f in fs[:limit])
            if len(fs) > limit:
                shown += f" (and {len(fs) - limit} more)"
            return shown

        if failed:
            message = f"Through-hole lead fit fails on {len(failed)} pad(s): {_refs(failed)}"
            if reach_failed or bore_sweep_failed:
                fail_kinds = []
                transverse_failed = [
                    f for f in findings if f.get("transverse_status", f["status"]) == "fail"
                ]
                if transverse_failed:
                    fail_kinds.append(f"{len(transverse_failed)} transverse")
                if reach_failed:
                    fail_kinds.append(f"{len(reach_failed)} reach")
                if bore_sweep_failed:
                    fail_kinds.append(f"{len(bore_sweep_failed)} bore sweep")
                message += f" ({', '.join(fail_kinds)})"
            if no_lead_pads:
                message += f" ({len(no_lead_pads)} pad(s) declared no-lead)"
            status: Literal["OK", "WARN", "FAIL"] = "FAIL"
        elif (
            unassessed
            or tolerance_unassessed
            or reach_unassessed
            or reach_tolerance_unassessed
            or bore_sweep_unassessed
            or not_applied
            or no_lead_not_applied
        ):
            bits = []
            if unassessed:
                bits.append(
                    f"{len(unassessed)} pad(s) unassessed "
                    "(no verified lead or prepared wire dimensions, or unsupported geometry)"
                )
            if tolerance_unassessed:
                bits.append(
                    f"{len(tolerance_unassessed)} pad(s) assessed without a finished-hole tolerance"
                )
            if reach_unassessed:
                bits.append(f"{len(reach_unassessed)} pad(s) have incomplete lead-reach evidence")
            if reach_tolerance_unassessed:
                bits.append(
                    f"{len(reach_tolerance_unassessed)} pad(s) assessed for reach without a "
                    "finished board-thickness tolerance"
                )
            if bore_sweep_unassessed:
                bits.append(
                    f"{len(bore_sweep_unassessed)} pad(s) have unassessed swept-bore clearance"
                )
            if not_applied:
                bits.append(f"{len(not_applied)} wire termination declaration(s) not applied")
            if no_lead_not_applied:
                bits.append(f"{len(no_lead_not_applied)} no-lead pad declaration(s) not applied")
            if no_lead_pads:
                bits.append(f"{len(no_lead_pads)} pad(s) declared no-lead")
            message = "Through-hole lead fit unverified: " + "; ".join(bits) + "; no failures"
            status = "WARN"
        else:
            assessed_count = len(findings) - len(no_lead_pads)
            if no_lead_pads:
                if assessed_count:
                    message = (
                        f"Through-hole lead fit verified: all {assessed_count} assessed plated "
                        f"through-hole pad(s) fit ({len(no_lead_pads)} pad(s) declared no-lead)"
                    )
                else:
                    message = (
                        f"Through-hole lead fit verified: {len(no_lead_pads)} plated "
                        "through-hole pad(s) declared no-lead"
                    )
            else:
                message = (
                    f"Through-hole lead fit verified: all {len(findings)} plated "
                    "through-hole pad(s) fit"
                )
            status = "OK"

        lines = [_format_lead_finding(f) for f in sorted(findings, key=_lead_finding_sort_key)]
        if len(lines) > 40:  # pragma: no cover - large boards
            lines = lines[:40] + [f"(and {len(lines) - 40} more pads in data.pads)"]
        lines.extend(f"Wire termination declaration not applied: {note}" for note in not_applied)
        lines.extend(f"No-lead pad declaration not applied: {note}" for note in no_lead_not_applied)
        lines.append(
            "Assessment covers centred geometric fit only (not lead pitch or placement tolerances)."
        )
        return PreflightResult(
            name=name,
            status=status,
            message=message,
            details="\n".join(lines),
            data=data,
        )

    def _check_assembly_lead_pitch(self, lead_fit: PreflightResult) -> PreflightResult | None:
        """Check simultaneous insertion of the specified pairs of straight round leads."""
        spec, errors, entries = self._assembly_assignments()
        declared = {
            ref: (index, entry)
            for ref, (index, entry) in entries.items()
            if entry.lead_pitch is not None or index in errors.lead_pitch
        }
        if not declared or self._pcb is None:
            return None
        order = self._finished_hole_order(spec)
        footprints = {fp.reference: fp for fp in self._pcb.footprints}
        per_pad = {(r["reference"], r["pad"]): r for r in (lead_fit.data or {}).get("pads", [])}
        pairs = []
        for ref, (index, entry) in declared.items():
            fp = footprints.get(ref)
            if fp is not None and fp.dnp:
                continue
            if index in errors.lead_pitch or fp is None or entry.lead_pitch is None:
                pairs.append(
                    {
                        "reference": ref,
                        "mpn": entry.part,
                        "status": "unassessed",
                        "reason": errors.lead_pitch.get(index, "no matching footprint"),
                    }
                )
            else:
                pairs.append(
                    _straight_lead_pair(fp, entry.lead_pitch, entry.part, per_pad, order, errors)
                )
        if not pairs:
            return None
        result = _combined_status(pairs)
        lines = []
        for pair in pairs:
            details = pair.get("reason") or (pair.get("fabricated") or {}).get("reason")
            margins = [
                f"{k} {pair[k]['pitch_margin_mm']:+.4f} mm"
                for k in (
                    "nominal",
                    "minimum_holes_at_nominal_pitch",
                    "nominal_holes_at_finished_pitch",
                    "position_model",
                    "fabricated",
                )
                if "pitch_margin_mm" in pair.get(k, {})
            ]
            lines.append(
                f"{pair['reference']} {','.join(pair.get('pads', []))} [{pair['mpn']}]: {pair['status']} "
                + ", ".join(margins + ([details] if details else []))
            )
        return PreflightResult(
            name="assembly_lead_pitch",
            status={"pass": "OK", "fail": "FAIL", "unassessed": "WARN"}[result],
            message=f"Straight-lead pair fit: {result} ({len(pairs)} assessed or declared pairs)",
            details="\n".join(lines),
            data={"pairs": pairs},
        )

    def _check_assembly_mounting_hole_fit(self) -> PreflightResult:
        """Compare declared mounting holes with their drawing and the order's hole interval.

        Issue #10476: a part assignment declares the mounting-hole pattern
        its package drawing requires (``bom_entries`` ``mounting_holes``:
        one or more pad numbers, inclusive finished-hole diameter limits and,
        for a pair, optional inclusive pitch limits).  For every placed,
        non-DNP reference this check judges the nominal drill and each
        evidenced end of the fabricator's finished-hole interval -- the
        general tolerance, or a documented guarantee covering the reference
        -- against the diameter limits, and the nominal pitch between the
        two holes against the pitch limits. A sourced hole-to-hole tolerance
        also bounds the finished pitch for the specified fab. Limits are inclusive and the
        verdicts precede display rounding.  A nominal mismatch is reported
        apart from a nominally correct hole whose order tolerance crosses a
        limit.  Missing or inapplicable order evidence, a slot or a missing
        pad leaves that measurement unassessed, never passed, and never
        hides another hole's result.  It is independent of
        :meth:`_check_assembly_lead_fit`.
        """
        name = "assembly_mounting_hole_fit"
        holes: list[dict] = []
        pitches: list[dict] = []
        invalid: list[dict] = []
        if self._pcb is None:
            return PreflightResult(
                name=name,
                status="OK",
                message="No PCB loaded; mounting-hole fit not assessed",
                data={
                    "diameters": holes,
                    "pitch": pitches,
                    "summary": _mounting_summary(
                        holes, pitches, invalid, _FinishedHoleOrder(None, None, None, None, ())
                    ),
                    "invalid_declarations": invalid,
                },
            )

        spec, spec_errors, entries = self._assembly_assignments()
        order = self._finished_hole_order(spec)
        assignments = list(spec.bom_entries or []) if spec is not None else []
        if spec_errors.tolerance:
            field = spec_errors.tolerance.partition(":")[0].removeprefix("invalid ")
            invalid.append({"field": field, "refs": [], "reason": spec_errors.tolerance})
        if spec_errors.tolerance_upper:
            invalid.append(
                {
                    "field": "finished_hole_tolerance_upper_mm",
                    "refs": [],
                    "reason": spec_errors.tolerance_upper,
                }
            )
        if spec_errors.pitch_tolerance:
            invalid.append(
                {
                    "field": spec_errors.pitch_tolerance.partition(":")[0].removeprefix("invalid "),
                    "refs": [],
                    "reason": spec_errors.pitch_tolerance,
                }
            )
        for row, reason in sorted(spec_errors.mounting.items()):
            refs = expand_ref_range(assignments[row].ref) if row < len(assignments) else []
            invalid.append(
                {"field": f"bom_entries[{row}].mounting_holes", "refs": refs, "reason": reason}
            )

        def _guarantee_index(item: tuple[str, str]) -> tuple[int, str]:
            index = item[0].partition("[")[2].partition("]")[0]
            return (int(index) if index.isdigit() else -1), item[0]

        for where, reason in sorted(spec_errors.guarantees.items(), key=_guarantee_index):
            invalid.append({"field": where, "refs": [], "reason": reason})

        guarantees: dict[str, FinishedHoleGuarantee] = {}
        for guarantee in order.guarantees:
            for ref_spec in guarantee.refs:
                for ref in expand_ref_range(ref_spec):
                    guarantees.setdefault(ref, guarantee)

        for fp in self._pcb.footprints:
            if fp.dnp or fp.reference not in entries:
                continue
            entry = entries[fp.reference][1]
            declaration = entry.mounting_holes
            if declaration is None:
                continue
            located = {number: _declared_pads(fp, number) for number in declaration.pads}
            for number, (found, missing_reason) in located.items():
                if not found:
                    holes.append(
                        {
                            "reference": fp.reference,
                            "pad": number,
                            "mpn": entry.part,
                            "hole": None,
                            "drawing": _drawing_record(declaration, declaration.hole_diameter),
                            "status": "unassessed",
                            "reason": missing_reason,
                        }
                    )
                    continue
                for pad in found:
                    holes.append(
                        _mounting_hole_finding(
                            fp.reference,
                            pad,
                            entry.part,
                            declaration,
                            order,
                            guarantees.get(fp.reference),
                            spec_errors,
                        )
                    )
            if declaration.pitch is not None:
                pitches.append(
                    _mounting_pitch_finding(
                        fp,
                        entry.part,
                        declaration,
                        declaration.pitch,
                        located,
                        order,
                        spec_errors.pitch_tolerance,
                    )
                )

        records = [*holes, *pitches]
        failed = [f for f in records if f["status"] == "fail"]
        unassessed = [f for f in records if f["status"] == "unassessed"]
        data: dict = {
            "diameters": holes,
            "pitch": pitches,
            "summary": _mounting_summary(holes, pitches, invalid, order),
            "invalid_declarations": invalid,
        }
        if not records and not invalid:
            return PreflightResult(
                name=name,
                status="OK",
                message=(
                    "No placed references with a mounting-hole declaration; "
                    "mounting-hole fit not applicable"
                ),
                data=data,
            )

        def _listed(fs: list[dict], limit: int = 5) -> str:
            shown = ", ".join(_mounting_where(f) for f in fs[:limit])
            if len(fs) > limit:
                shown += f" (and {len(fs) - limit} more)"
            return shown

        if failed:
            status: Literal["OK", "WARN", "FAIL"] = "FAIL"
            message = f"Mounting-hole fit fails on {len(failed)} measurement(s): {_listed(failed)}"
        elif unassessed or invalid:
            status = "WARN"
            bits = []
            unassessed_holes = [f for f in holes if f["status"] == "unassessed"]
            unassessed_pitch = [f for f in pitches if f["status"] == "unassessed"]
            if unassessed_holes:
                bits.append(
                    f"{len(unassessed_holes)} hole(s) unassessed "
                    "(unsupported geometry or incomplete order evidence)"
                )
            if unassessed_pitch:
                bits.append(f"{len(unassessed_pitch)} pitch pair(s) unassessed")
            if invalid:
                bits.append(
                    f"{len(invalid)} invalid declaration(s): "
                    + ", ".join(item["field"] for item in invalid)
                )
            message = "Mounting-hole fit unverified: " + "; ".join(bits) + "; no failures"
        else:
            status = "OK"
            message = (
                f"Mounting-hole fit verified: all {len(holes)} mounting hole(s) "
                "within drawing limits"
            )
            if pitches:
                scope = "nominal" if order.pitch_tolerance is None else "finished"
                message += f" and {len(pitches)} {scope} pitch pair(s)"

        lines = [
            _format_mounting_finding(f) for f in sorted(records, key=_mounting_finding_sort_key)
        ]
        for item in invalid:
            where = item["field"]
            if item["refs"]:
                where += f" ({', '.join(item['refs'])})"
            lines.append(f"invalid declaration {where}: {item['reason']}")
        if len(lines) > 40:  # pragma: no cover - large boards
            lines = lines[:40] + [f"(and {len(lines) - 40} more in data.diameters and data.pitch)"]
        if order.pitch_tolerance is None:
            lines.append(
                "Pitch is the nominal distance between hole centres on the PCB; "
                "fabricated hole-position tolerances are not assessed."
            )
        return PreflightResult(
            name=name,
            status=status,
            message=message,
            details="\n".join(lines),
            data=data,
        )

    def _check_assembly_smd_land_pattern(self) -> PreflightResult:
        """Compare placed two-terminal SMD copper against declared MPN drawings.

        Issue #10505: a designer declares a source-attributed manufacturer SMD
        land pattern on a ``.kct`` ``bom_entries`` assignment (``land_pattern:``
        with pad shape, depth along the terminal axis, transverse width,
        pitch/outer span, and mandatory drawing/page ``source``).  This check
        reads the placed PCB without mutating it, undoes footprint rotation and
        front-to-back mirroring, and compares both copper pads' shape, depth,
        width, center pitch, and outer copper span within ``+/-0.001 mm``.

        Matching by footprint or package family name alone never verifies a
        part: only a valid pattern declared for the reference's exact BOM MPN
        counts.  Missing MPNs, missing or source-less declarations, and
        unusable pad geometry are reported as unassessed with explicit reasons
        without hiding findings on other references.

        A reference with no ``bom_entries`` assignment keeps ``mpn`` unset and
        stays unassessed, but its finding carries the placed footprint's own
        MPN property as ``pcb_mpn`` (``mpn_source: "pcb_property"``) so the
        part still awaiting a drawing is named.  That value is never used to
        select a pattern (Issue #10830).

        Issue #11021 extends the declaration to numbered multi-pad lands.
        Such a footprint is assessed only when its own row declares a pattern
        or its exact MPN has one on another row, so multi-pad parts with no
        drawing stay out of the dimensional findings and appear in coverage.  A declared paste aperture
        adds a ``stencil`` check that records whether the supplied evidence
        (board paste layer, target preset) covers it.

        Issue #11122 lets a two-terminal declaration carry the drawing's
        per-dimension ``drawing_limits`` and a conditional
        ``fab_edge_allowance_mm``.  The finding then keeps three results
        apart: the nominal drawing fit (which no longer decides a limited
        dimension), the artwork against the drawing limits, and -- only with
        an allowance -- the finished copper as an engineer's sensitivity
        calculation, labelled conditional because the allowance is a
        board-order assumption until the supplier accepts it.  A declaration
        with neither field produces exactly the finding it did before.

        Issue #11162 gives a numbered declaration the same machinery in the
        numbered form: ``drawing_limits`` and a separately sourced
        ``project_limits`` over each land's shorter (``land_width``) and longer
        (``land_length``) extent and the edge-to-edge ``adjacent_gap`` of every
        pair of lands that face each other, plus the same conditional
        ``fab_edge_allowance_mm``.  The placed lands and gaps are checked
        against each block and reported as separate records by origin, so a
        manufacturer maximum and a project minimum on one dimension both
        stand.  The pin-by-pin nominal comparison still runs and still decides
        the copper check.

        Issue #11274 adds an ``edge_budget`` record to every finding that
        declares limits and a board-level ``data["edge_budget"]``: the largest
        symmetric per-edge copper movement the artwork's smallest margin
        permits, halved because the finished span moves by ``2 x`` the
        allowance, with every limiting feature and, board-wide, every limiting
        reference named.  It is the engineer's derived design budget, kept
        apart from the proposed order tolerance and from any supplier's
        accepted process, and it never changes a status.
        """
        name = "assembly_smd_land_pattern"
        if self._pcb is None:
            return PreflightResult(
                name=name,
                status="OK",
                message="No PCB loaded; SMD land pattern not assessed",
                data={
                    "components": [],
                    "tolerance_mm": _SMD_DIM_TOLERANCE_MM,
                    "summary": {"components": 0, "passed": 0, "failed": 0, "unassessed": 0},
                },
            )

        from ..schema.bom import footprint_mpn

        spec, spec_errors = self._load_project_spec()
        entries: dict[str, tuple[int, BOMEntry]] = {}
        patterns_by_mpn: dict[str, dict[tuple, SmdLandPattern]] = {}
        if spec is not None:
            from .bom_spec_overlay import expand_ref_range

            for row, assignment in enumerate(spec.bom_entries or []):
                mpn_key = assignment.part.strip()
                if mpn_key and assignment.land_pattern is not None:
                    sig = _smd_pattern_signature(assignment.land_pattern)
                    patterns_by_mpn.setdefault(mpn_key, {})[sig] = assignment.land_pattern
                for ref in expand_ref_range(assignment.ref):
                    entries[ref] = (row, assignment)

        preset_plots_paste = _smd_preset_plots_paste(self.manufacturer)
        findings: list[dict] = []
        undeclared_multi_pad: list[str] = []
        for fp in self._pcb.footprints:
            if (
                fp.dnp
                or fp.exclude_from_bom
                or "board_only" in getattr(fp, "attr_flags", ())
                or is_through_hole_footprint(fp)
            ):
                continue

            copper_pads = _copper_smd_pads(fp)
            entry_pair = entries.get(fp.reference)
            has_applicable_pattern = entry_pair is not None and (
                entry_pair[1].land_pattern is not None
                or entry_pair[0] in spec_errors.land_patterns
                or entry_pair[1].part.strip() in patterns_by_mpn
            )
            if len(copper_pads) != 2 and not has_applicable_pattern:
                if len(copper_pads) > 2:
                    undeclared_multi_pad.append(fp.reference)
                continue

            mpn: str | None = None
            pcb_mpn: str | None = None
            pattern: SmdLandPattern | None = None
            pattern_error: str | None = None
            declares_limits = False
            if entry_pair is None:
                pcb_mpn = footprint_mpn(fp.properties) or None
                pattern_error = (
                    f"no MPN or SMD land pattern: reference {fp.reference} has no "
                    "bom_entries assignment in the project spec"
                )
            else:
                row, entry = entry_pair
                mpn = entry.part.strip() or None
                if mpn is None:
                    pattern_error = f"missing MPN on bom_entries assignment for {fp.reference}"
                elif row in spec_errors.land_patterns:
                    pattern_error = spec_errors.land_patterns[row]
                    declares_limits = row in spec_errors.limited_land_patterns
                elif entry.land_pattern is not None:
                    pattern = entry.land_pattern
                else:
                    mpn_patterns = patterns_by_mpn.get(mpn)
                    if mpn_patterns and len(mpn_patterns) == 1:
                        pattern = next(iter(mpn_patterns.values()))
                    elif mpn_patterns and len(mpn_patterns) > 1:
                        pattern_error = f"conflicting SMD land-pattern declarations for MPN {mpn}"
                    else:
                        pattern_error = f"no verified SMD land pattern declared for MPN {mpn}"

            findings.append(
                _smd_land_pattern_finding(
                    fp,
                    mpn,
                    pattern,
                    pattern_error,
                    pcb_mpn,
                    pcb=self._pcb,
                    preset_plots_paste=preset_plots_paste,
                    preset_name=self.manufacturer,
                    declares_limits=declares_limits,
                )
            )

        passed = [f for f in findings if f["status"] == "pass"]
        failed = [f for f in findings if f["status"] == "fail"]
        unassessed = [f for f in findings if f["status"] == "unassessed"]
        data: dict = {
            "components": findings,
            "tolerance_mm": _SMD_DIM_TOLERANCE_MM,
            "summary": {
                "components": len(findings),
                "passed": len(passed),
                "failed": len(failed),
                "unassessed": len(unassessed),
            },
        }
        edge_budget = _smd_board_edge_budget(findings)
        if edge_budget is not None:
            data["edge_budget"] = edge_budget

        coverage_note = ""
        if undeclared_multi_pad:
            data["undeclared_multi_pad_references"] = sorted(
                undeclared_multi_pad, key=_ref_sort_key
            )
            coverage_note = (
                f"{len(undeclared_multi_pad)} multi-pad SMD component(s) "
                "had no applicable land-pattern declaration"
            )

        if not findings:
            return PreflightResult(
                name=name,
                status="OK",
                message=(
                    f"No SMD land patterns assessed. {coverage_note}"
                    if coverage_note
                    else "No populated two-terminal SMD chips; SMD land-pattern check not applicable"
                ),
                data=data,
            )

        # Existing manifests describe two-terminal chips; only widen the
        # wording when a numbered multi-pad declaration is among the findings.
        numbered = any(f.get("mode") == "pads" for f in findings)
        kind = "SMD" if numbered else "two-terminal SMD"

        def _refs(fs: list[dict], limit: int = 5) -> str:
            shown = ", ".join(f["reference"] for f in fs[:limit])
            if len(fs) > limit:
                shown += f" (and {len(fs) - limit} more)"
            return shown

        if failed:
            message = f"SMD land pattern mismatch on {len(failed)} component(s): {_refs(failed)}"
            status: Literal["OK", "WARN", "FAIL"] = "FAIL"
        elif unassessed:
            message = (
                f"SMD land pattern unverified: {len(unassessed)} {kind} "
                "component(s) unassessed (missing MPN, source, or usable geometry); no failures"
            )
            status = "WARN"
        else:
            scope = f"{len(findings)} assessed" if coverage_note else f"all {len(findings)}"
            message = (
                f"SMD land pattern verified: {scope} {kind} component(s) match declared drawings"
            )
            status = "OK"

        if coverage_note:
            message += f". {coverage_note}"

        ordered = sorted(findings, key=_smd_finding_sort_key)
        if len(ordered) > 40:
            # Truncation keeps the sites that govern the board edge budget visible.
            ordered = _smd_governing_first(ordered, data.get("edge_budget"))
        lines = [_format_smd_land_pattern_finding(f) for f in ordered]
        if len(lines) > 40:  # pragma: no cover - large boards
            lines = lines[:40] + [f"(and {len(lines) - 40} more components in data.components)"]
        lines.append(
            f"Dimensional comparison tolerance: +/-{_SMD_DIM_TOLERANCE_MM:.{_SMD_DIM_DECIMALS}f} mm "
            f"({kind} copper pads; placement rotation and mirroring undone)."
        )
        return PreflightResult(
            name=name,
            status=status,
            message=message,
            details="\n".join(lines),
            data=data,
        )

    def _thickness_only_hint(self, info: dict) -> str:
        """Name the thicknesses that offer the declared copper, when only thickness misses."""
        try:
            from ..manufacturers import get_profile

            profile = get_profile(self.manufacturer)
            layers = info["layers"]
            outer, inner = info["stackup_outer_oz"], info["stackup_inner_oz"]
            found: set[float] = set()
            for (n_layers, _nominal), orders in profile.copper_orders_by_size.items():
                if n_layers != layers:
                    continue
                for opt_outer, opt_inner in (order.option for order in orders):
                    if (outer is None or _oz_close(outer, opt_outer)) and (
                        inner is None or opt_inner <= 0 or _oz_close(inner, opt_inner)
                    ):
                        found.update(
                            profile.copper_order_thicknesses(layers, (opt_outer, opt_inner))
                        )
        except Exception as e:  # noqa: BLE001 - hint is best-effort
            logger.debug("Could not derive thickness hint: %s", e)
            return ""
        if not found:
            return ""
        listed = ", ".join(f"{t:g} mm" for t in sorted(found))
        return f"This copper is offered only at {listed} board thickness."

    def _check_stackup_copper(self) -> PreflightResult:
        """Fail when the stackup's copper weight is not one the fab order provides (#7209)."""
        if self._pcb is None:
            return PreflightResult(
                name="stackup_copper",
                status="OK",
                message="No PCB loaded; stackup copper not reconciled",
            )
        info = resolve_ordered_copper(self._pcb, self.manufacturer)
        status = info["status"]
        if status == "match":
            message = (
                f"Stackup copper matches the {self.manufacturer} order "
                f"(outer {_fmt_oz(info['ordered_outer_oz'])}, "
                f"inner {_fmt_oz(info['ordered_inner_oz'])})"
            )
            if info.get("construction"):
                # Issue #10925: name the recognised construction and the DFM
                # entry the package's floors resolve to.
                message += f"; construction {info['construction']}"
                entry = (info.get("dfm_table") or {}).get("entry")
                if entry:
                    message += f", DFM entry {entry}"
            return PreflightResult(name="stackup_copper", status="OK", message=message)
        if status == "mismatch":
            offered = "; ".join(
                f"outer {_fmt_oz(o)} / inner {_fmt_oz(i)}" for o, i in info["profile_options"]
            )
            thickness_hint = (
                self._thickness_only_hint(info) if info["board_thickness_mm"] is not None else ""
            )
            if thickness_hint:
                return PreflightResult(
                    name="stackup_copper",
                    status="FAIL",
                    message=(
                        f"Board stackup declares outer {_fmt_oz(info['stackup_outer_oz'])} / "
                        f"inner {_fmt_oz(info['stackup_inner_oz'])} copper, which "
                        f"{self.manufacturer} does not provide for {info['layers']} layers "
                        f"at {info['board_thickness_mm']:g} mm board thickness"
                    ),
                    details=(
                        f"Profile offers at this thickness: {offered}. {thickness_hint} "
                        "Set the board thickness to an offered value, or correct the "
                        "stackup to an offered build. To enable another thickness, add it "
                        "to the profile's thickness-keyed copper_orders_by_size, not "
                        "design_rules (which would grant the copper at every thickness)."
                    ),
                )
            return PreflightResult(
                name="stackup_copper",
                status="FAIL",
                message=(
                    f"Board stackup declares outer {_fmt_oz(info['stackup_outer_oz'])} / "
                    f"inner {_fmt_oz(info['stackup_inner_oz'])} copper, which "
                    f"{self.manufacturer} does not provide for {info['layers']} layers"
                ),
                details=(
                    f"Profile offers: {offered}. The ampacity gate trusts the stackup, so "
                    "the board could pass on copper nobody orders. Correct the stackup to an "
                    "offered build, or, if the fab does offer this copper at every board "
                    "thickness, add the option to the manufacturer profile's design_rules."
                ),
            )
        return PreflightResult(
            name="stackup_copper",
            status="OK",
            message="No usable stackup copper to reconcile; profile default copper applies",
        )

    def _check_tht_in_cpl(self) -> PreflightResult:
        """Warn when THT components are present on a board targeting an SMT-only assembler."""
        if self._pcb is None:
            return PreflightResult(
                name="tht_in_cpl",
                status="WARN",
                message="Cannot check THT components: PCB not loaded",
            )

        tht_refs = [
            fp.reference
            for fp in self._pcb.footprints
            if is_through_hole_footprint(fp)
            and not getattr(fp, "exclude_from_pos_files", False)
            and not getattr(fp, "dnp", False)
        ]

        if not tht_refs:
            return PreflightResult(
                name="tht_in_cpl",
                status="OK",
                message="No through-hole components in CPL-eligible footprints",
            )

        refs = ", ".join(sorted(tht_refs)[:10])
        suffix = f" (and {len(tht_refs) - 10} more)" if len(tht_refs) > 10 else ""

        if self._exclude_tht:
            return PreflightResult(
                name="tht_in_cpl",
                status="OK",
                message=f"{len(tht_refs)} through-hole component(s) excluded from CPL",
                details=f"THT references: {refs}{suffix}",
            )

        if self._fab_family in self._SMT_ONLY_MANUFACTURERS:
            return PreflightResult(
                name="tht_in_cpl",
                status="WARN",
                message=(
                    f"{len(tht_refs)} through-hole component(s) in CPL "
                    f"for SMT-only assembler ({self.manufacturer})"
                ),
                details=f"THT references: {refs}{suffix}; use --include-tht to keep them or they will be auto-excluded",
            )

        return PreflightResult(
            name="tht_in_cpl",
            status="OK",
            message=f"{len(tht_refs)} through-hole component(s) included in CPL",
            details=f"THT references: {refs}{suffix}",
        )

    # ------------------------------------------------------------------
    # Assembly-capability checks (Issue #7204)
    # ------------------------------------------------------------------

    def _assembly_profile(self) -> ManufacturerProfile | None:
        """The manufacturer profile, or ``None`` when it cannot be resolved."""
        if not self._assembly_profile_resolved:
            self._assembly_profile_resolved = True
            try:
                from ..manufacturers import get_profile

                self._assembly_profile_cache = get_profile(self.manufacturer)
            except Exception:
                self._assembly_profile_cache = None
        return self._assembly_profile_cache

    def _assembly_tiers(self) -> list[AssemblyCapabilities]:
        """The fab's PCBA service tiers, cheapest first (``[]`` = PCB-only)."""
        profile = self._assembly_profile()
        if profile is None:
            return []
        return profile.get_assembly_tiers()

    def _is_tiered(self) -> bool:
        """Whether the fab publishes more than one PCBA service tier."""
        profile = self._assembly_profile()
        return bool(profile is not None and profile.assembly_tiers)

    def _fab_display_name(self) -> str:
        profile = self._assembly_profile()
        return profile.name if profile is not None else self.manufacturer

    def _selected_tier(self) -> tuple[int, str]:
        """Index of the tier to judge against, plus a note for ``details``.

        ``auto`` (and any unmatched name) selects the cheapest tier.
        """
        requested = (self.config.assembly_tier or "auto").strip().lower()
        if requested == "auto":
            return 0, ""
        tiers = self._assembly_tiers()
        if not self._is_tiered():
            return 0, (
                f"{self._fab_display_name()} publishes a single assembly service; "
                f"--assembly-tier {requested} ignored"
            )
        for idx, tier in enumerate(tiers):
            name = (tier.tier_name or "").lower()
            if name == requested or name.split(" ")[0] == requested:
                return idx, ""
        names = ", ".join((t.tier_name or "?").split(" ")[0].lower() for t in tiers)
        return 0, f"unknown assembly tier '{requested}' (choices: auto, {names}); using auto"

    def _cpl_footprints(self) -> list:
        """Footprints that land in the CPL (same filter as ``extract_placements``)."""
        if self._pcb is None:
            return []
        return [
            fp
            for fp in self._pcb.footprints
            if not getattr(fp, "exclude_from_pos_files", False)
            and not getattr(fp, "dnp", False)
            and not (self._exclude_tht and is_through_hole_footprint(fp))
        ]

    def _check_bottom_side_in_cpl(self) -> PreflightResult:
        """Flag bottom-side CPL parts and the assembly tier they require.

        Always WARN (never FAIL), even under ``--strict-preflight`` or an
        explicit ``--assembly-tier``: double-sided placement is a cost and
        service-tier decision, not an unbuildable board.
        """
        name = "bottom_side_in_cpl"
        bottom = sorted(
            (fp.reference for fp in self._cpl_footprints() if fp.layer == "B.Cu"),
            key=_ref_sort_key,
        )
        if not bottom:
            return PreflightResult(
                name=name,
                status="OK",
                message="No bottom-side components in CPL (single-sided assembly)",
            )

        refs = ", ".join(bottom[:10])
        suffix = f" (and {len(bottom) - 10} more)" if len(bottom) > 10 else ""
        details = f"Bottom-side references: {refs}{suffix}"
        fab = self._fab_display_name()
        tiers = self._assembly_tiers()
        need = next((t for t in tiers if t.supports_double_sided), None)
        count = f"{len(bottom)} bottom-side component(s)"

        if need is None:
            message = f"{count}: {fab}'s assembly service does not list double-sided placement"
        elif self._is_tiered():
            terms = ["double-sided"]
            if need.requires_rails_and_fiducials:
                terms.append("edge rails + fiducials required")
            if need.min_build_days:
                terms.append(f">={need.min_build_days}-day build")
            message = f"{count}: requires {fab} {need.display_name} ({'; '.join(terms)})"
        else:
            message = f"{count}: double-sided assembly (two placement passes, higher cost)"

        size = self._board_size_mm()
        if need is not None and need.min_board_size_mm and size is not None:
            board = sorted(size)
            minimum = sorted(need.min_board_size_mm)
            if board[0] < minimum[0] or board[1] < minimum[1]:
                min_w, min_h = need.min_board_size_mm
                message += (
                    f"; board is {size[0]:.1f}x{size[1]:.1f} mm, below "
                    f"{need.display_name}'s {min_w:g}x{min_h:g} mm single-PCB "
                    "minimum: panelize (`kct panel`)"
                )

        return PreflightResult(name=name, status="WARN", message=message, details=details)

    def _assembly_requirements(self) -> list[_AssemblyRequirement]:
        """Package/pitch requirements of every CPL part (lib id first, then measured)."""
        reqs: list[_AssemblyRequirement] = []
        for fp in self._cpl_footprints():
            lib_id = getattr(fp, "name", "") or ""
            ref = getattr(fp, "reference", "") or lib_id
            reqs.extend(_requirements_for_footprint(ref, lib_id, getattr(fp, "pads", ())))
        return reqs

    def _check_assembly_package_limits(self) -> PreflightResult:
        """Compare chip package size and IC/BGA pitch against the PCBA tier(s).

        Within the selected tier -> OK.  Beyond it but within a costlier tier
        -> WARN naming the tier needed.  Beyond every tier the fab offers ->
        FAIL (no service at that fab can place it), except for pitches that
        were *measured* from pads rather than read from the lib id, which cap
        at WARN because the measurement is a heuristic.
        """
        name = "assembly_package_limits"
        tiers = self._assembly_tiers()
        tiered = self._is_tiered()
        fab = self._fab_display_name()
        selected_idx, note = self._selected_tier()
        selected = tiers[selected_idx]
        auto = (self.config.assembly_tier or "auto").strip().lower() == "auto"

        reqs = self._assembly_requirements()
        impossible: list[_AssemblyRequirement] = []
        needs: dict[int, list[_AssemblyRequirement]] = {}
        required_idx = 0
        for req in reqs:
            idx = next((i for i, t in enumerate(tiers) if req.fits(t)), None)
            if idx is None:
                impossible.append(req)
                continue
            required_idx = max(required_idx, idx)
            if idx > selected_idx:
                needs.setdefault(idx, []).append(req)

        def _limits(tier: AssemblyCapabilities) -> str:
            parts = []
            if tier.min_package:
                parts.append(f"min package {tier.min_package}")
            parts.append(f"IC pitch {tier.min_component_pitch_mm:g} mm")
            parts.append(f"BGA pitch {tier.min_bga_pitch_mm:g} mm")
            return ", ".join(parts)

        def _join(items: list[_AssemblyRequirement]) -> str:
            shown = "; ".join(r.describe() for r in items[:10])
            if len(items) > 10:
                shown += f" (and {len(items) - 10} more)"
            return shown

        detail_lines: list[str] = []
        if note:
            detail_lines.append(note)
        detail_lines.append(f"{len(reqs)} package/pitch requirement(s) checked")

        if impossible:
            hard = [r for r in impossible if not r.measured]
            detail_lines.append(f"Beyond every {fab} assembly tier: {_join(impossible)}")
            for idx in sorted(needs):
                detail_lines.append(f"Needs {tiers[idx].display_name}: {_join(needs[idx])}")
            best = tiers[-1]
            where = f"{fab} {best.display_name}" if tiered else f"{fab} assembly"
            return PreflightResult(
                name=name,
                status="FAIL" if hard else "WARN",
                message=(
                    f"{len(impossible)} part(s) beyond {where} limits ({_limits(best)})"
                    + ("" if hard else "; pitch measured from pads, verify")
                ),
                details="; ".join(detail_lines),
            )

        if needs:
            top = max(needs)
            flagged = [r for idx in sorted(needs) for r in needs[idx]]
            detail_lines.append(f"Parts: {_join(flagged)}")
            if auto:
                message = (
                    f"Cheapest {fab} tier that fits: {tiers[top].display_name} "
                    f"({len(flagged)} part(s) beyond {selected.display_name} limits: "
                    f"{_limits(selected)})"
                )
            else:
                message = (
                    f"{len(flagged)} part(s) beyond {fab} {selected.display_name} limits; "
                    f"requires {tiers[top].display_name}"
                )
            return PreflightResult(
                name=name, status="WARN", message=message, details="; ".join(detail_lines)
            )

        if tiered:
            if auto:
                message = (
                    f"All placed packages fit {fab} {tiers[required_idx].display_name} "
                    f"({_limits(tiers[required_idx])})"
                )
            else:
                message = (
                    f"All placed packages within {fab} {selected.display_name} limits "
                    f"({_limits(selected)})"
                )
        else:
            message = f"All placed packages within {fab} assembly limits ({_limits(selected)})"
        return PreflightResult(
            name=name, status="OK", message=message, details="; ".join(detail_lines)
        )

    def _check_bom_fields(self) -> PreflightResult:
        """Check that BOM items have required fields for manufacturing."""
        try:
            bom = self._load_bom()
        except Exception as e:
            return PreflightResult(
                name="bom_fields",
                status="WARN",
                message=f"Could not extract BOM: {e}",
            )

        if not bom.items:
            return PreflightResult(
                name="bom_fields",
                status="WARN",
                message="BOM has no items",
            )

        # Check for items missing footprint
        missing_fp = [item for item in bom.items if not item.footprint and not item.is_virtual]
        # Check for items missing value
        missing_val = [item for item in bom.items if not item.value and not item.is_virtual]
        # Check for LCSC part numbers (warn only)
        missing_lcsc = [
            item for item in bom.items if not item.lcsc and not item.is_virtual and not item.dnp
        ]

        issues: list[str] = []
        # Informational notes that do NOT constitute a problem (e.g. missing
        # LCSC fields that the spec overlay will populate).  Kept separate so
        # they never inflate the problem count or force a WARN status.
        notes: list[str] = []
        status: Literal["OK", "WARN", "FAIL"] = "OK"

        if missing_fp:
            refs = ", ".join(item.reference for item in missing_fp[:5])
            issues.append(f"{len(missing_fp)} item(s) missing footprint: {refs}")
            status = "FAIL"

        if missing_val:
            refs = ", ".join(item.reference for item in missing_val[:5])
            issues.append(f"{len(missing_val)} item(s) missing value: {refs}")
            if status != "FAIL":
                status = "WARN"

        if missing_lcsc:
            total = len([i for i in bom.items if not i.is_virtual and not i.dnp])
            # Preflight loads a *raw* BOM (Step 0) before the assembly
            # pipeline applies the spec overlay (Step 1).  Items whose LCSC
            # will be populated from the project ``.kct`` spec are not
            # genuinely missing -- warning about them here produces a false
            # positive (issue #3926).  Resolve which refs the spec covers and
            # only warn about the genuinely-unresolved remainder.
            spec_lcsc_refs = self._spec_lcsc_refs()
            unresolved = [item for item in missing_lcsc if item.reference not in spec_lcsc_refs]
            resolvable = len(missing_lcsc) - len(unresolved)

            if unresolved:
                msg = f"{len(unresolved)}/{total} active item(s) missing LCSC part number"
                if resolvable:
                    msg += f" ({resolvable} resolvable from spec)"
                issues.append(msg)
                if status != "FAIL":
                    status = "WARN"
            elif resolvable:
                # Every missing-LCSC item is covered by the spec overlay:
                # record an informational note instead of a false WARN.
                notes.append(f"{resolvable} active item(s) will receive LCSC from spec overlay")

        if not issues:
            active_count = len([i for i in bom.items if not i.is_virtual])
            return PreflightResult(
                name="bom_fields",
                status="OK",
                message=f"All {active_count} BOM items have required fields",
                details="; ".join(notes),
            )

        return PreflightResult(
            name="bom_fields",
            status=status,
            message=f"BOM field issues: {len(issues)} problem(s)",
            details="; ".join(issues + notes),
        )

    def check_bom_lcsc_values(self) -> PreflightResult:
        """Run the ``bom_lcsc_values`` check on its own (Issue #7260).

        The same check :meth:`run_all` runs, for callers that only need the
        LCSC value/package verdict (the MCP ``validate_assembly_bom`` tool).
        Loads the PCB first, when it parses, so the IC package-family /
        pin-count clause (#7166) sees the board's footprints.
        """
        if self._pcb is None and self.pcb_path.exists():
            with contextlib.suppress(Exception):
                from ..schema.pcb import PCB

                self._pcb = PCB.load(str(self.pcb_path))  # type: ignore[assignment]
        return self._check_bom_lcsc_values()

    def _default_parts_catalog(self, cache: PartsCache | None) -> JlcpartsCatalog | None:
        """The offline jlcparts catalog for a lookup that injected none.

        Beside an injected ``parts_cache`` the catalog is the one next to that
        cache's ``parts.db``, so the caller's directory is the only one read.
        With nothing injected it is wherever
        :func:`~kicad_tools.parts.jlcparts_catalog.get_catalog_path` resolves,
        so ``KCT_JLCPARTS_CATALOG`` reaches a session whose runtime redirected
        ``XDG_CACHE_HOME`` (issue #10655).  Returns ``None`` when there is no
        cache to sit beside or the reader cannot be built: the lookup then
        proceeds as with no catalog on disk.
        """
        if cache is None:
            return None
        try:
            from ..parts.jlcparts_catalog import CATALOG_FILENAME, JlcpartsCatalog

            if not self._parts_cache_injected:
                return JlcpartsCatalog()
            return JlcpartsCatalog(Path(cache.db_path).parent / CATALOG_FILENAME)
        except Exception:
            return None

    def _check_bom_lcsc_values(self) -> PreflightResult:
        """Validate assigned LCSC parts against known value AND package.

        For every active BOM item that HAS an LCSC number, look the part
        up in the local parts cache, falling back to the offline jlcparts
        catalog (read-only; no network, nothing written to the cache).
        When the part is known and its parametric value clearly disagrees
        with the BOM row value (e.g. 100nF part on a 16nF row -- issue
        #3590), its chip package disagrees with the row's footprint (an
        0402 part on 0805 footprints -- issue #3597), or its IC package
        family / pin count disagrees with the PCB footprint (a SOT-25-5
        part on a SOT-23-6 footprint -- issue #7166), the check FAILS.

        Items whose part is in neither source cannot be validated.  They
        are counted separately and turn the result into a WARN that names
        them (issue #7166): "not checked" must never read as "checked and
        fine".  The WARN never blocks export, even under
        ``--strict-preflight`` -- a fresh CI runner has an empty cache.

        A known part on a ``PinHeader_RxC`` / ``PinSocket_RxC`` footprint
        whose record states no readable pin count (or conflicting ones) is
        ``unverified`` too (issue #7446), tagged with its reason.  By default
        it joins the same WARN.  Under ``strict_report_source`` (set from
        ``--strict-preflight``, as for the #7091 report-source check) it is a
        FAIL: unlike a cache miss it is a deterministic fact about the part
        record, and the check that matters -- does a 2-pin part sit on an
        8-pin header? -- never ran.  Parts missing from the cache stay WARN
        even under strict.
        """
        try:
            bom = self._load_bom()
            items = self._items_with_spec_overlay(bom)
        except Exception as e:
            return PreflightResult(
                name="bom_lcsc_values",
                status="WARN",
                message=f"Could not extract BOM: {e}",
            )

        try:
            cache = self._get_parts_cache()
        except Exception as e:
            return PreflightResult(
                name="bom_lcsc_values",
                status="WARN",
                message=f"Parts cache unavailable for LCSC value validation: {e}",
            )

        catalog = self._parts_catalog
        if catalog is None:
            catalog = self._default_parts_catalog(cache)

        from .lcsc_value_check import (
            UNVERIFIED_HEADER_REASONS,
            MakerConflict,
            find_maker_conflict,
            verify_lcsc_assignment,
        )

        # PCB pad numbers per reference, for the IC pin-count check.  A
        # reference carried by more than one footprint is ambiguous: give it
        # no pads (the check then falls back to the footprint name).
        pads_by_ref: dict[str, list[str] | None] = {}
        if self._pcb is not None:
            for fp in self._pcb.footprints:
                pads = [str(p.number) for p in fp.pads]
                pads_by_ref[fp.reference] = None if fp.reference in pads_by_ref else pads

        mismatches: list[str] = []
        unverified: list[str] = []
        header_unverified: list[str] = []
        maker_conflict_groups: dict[tuple[str, str, MakerConflict, str | None], list[str]] = {}
        sources: set[str] = set()
        exemptions = self._spec_exemptions()
        exempt_seen: dict[str, tuple[str, str]] = {}
        exempt_conflicts: list[str] = []
        bom_refs = {i.reference for i in items}
        stale_exempt = sorted(r for r in exemptions if r not in bom_refs)
        assigned = 0
        for item in items:
            if item.is_virtual or item.dnp:
                continue
            if not item.lcsc:
                if item.reference in exemptions:
                    exempt_seen[item.reference] = exemptions[item.reference]
                continue
            assigned += 1
            verdict = verify_lcsc_assignment(
                cache,
                catalog,
                item.lcsc,
                item.value,
                item.reference,
                footprint=item.footprint,
                pad_numbers=pads_by_ref.get(item.reference),
            )
            if verdict.source:
                sources.add(verdict.source)
            if item.reference in exemptions:
                if (
                    verdict.status == "unverified"
                    and verdict.reason not in UNVERIFIED_HEADER_REASONS
                ):
                    # Declared non-LCSC part carrying a number no source knows:
                    # accepted, but recorded (issue #8261).  This is the ONLY
                    # verdict an exemption softens.
                    assigned -= 1
                    exempt_seen[item.reference] = exemptions[item.reference]
                    continue
                # A real LCSC part is on the BOM row: spec and BOM disagree.
                # Record the conflict, then judge the part like any other ref
                # -- an exemption must never hide a wrong part (#8113) or a
                # strict header FAIL (issue #8261 review).
                ex_cat, ex_why = exemptions[item.reference]
                exempt_conflicts.append(f"{item.reference} -> {item.lcsc} [{ex_cat}: {ex_why}]")
            if verdict.status == "unverified":
                if verdict.reason in UNVERIFIED_HEADER_REASONS:
                    entry = f"{item.reference} -> {item.lcsc} ({verdict.reason})"
                    header_unverified.append(entry)
                    unverified.append(entry)
                else:
                    unverified.append(f"{item.reference} -> {item.lcsc}")
                continue
            if verdict.mismatch is not None:
                mismatches.append(
                    f"{item.reference} ({item.value}) -> {item.lcsc}: "
                    f"{verdict.mismatch.describe()} [{verdict.source}]"
                )
                continue
            if verdict.part is not None:
                item_datasheet = item.datasheet or next(
                    (v for k, v in item.properties.items() if k.lower() == "datasheet" and v),
                    "",
                )
                maker_conflict = find_maker_conflict(
                    item.manufacturer,
                    item_datasheet,
                    verdict.part,
                )
                if maker_conflict is not None:
                    key = (item.lcsc, item.value, maker_conflict, verdict.source)
                    maker_conflict_groups.setdefault(key, []).append(item.reference)

        maker_conflicts: list[str] = [
            f"{', '.join(refs)} ({value}) -> {lcsc}: {conflict.describe()} [{source}]"
            for (lcsc, value, conflict, source), refs in maker_conflict_groups.items()
        ]
        maker_note = (
            f"; {len(maker_conflicts)} manufacturer/datasheet review item(s)"
            if maker_conflicts
            else ""
        )

        def _maker_suffix(*, lead: bool = False) -> str:
            if not maker_conflicts:
                return ""
            shown_mc = "; ".join(maker_conflicts[:8])
            extra_mc = f" (and {len(maker_conflicts) - 8} more)" if len(maker_conflicts) > 8 else ""
            text = f"manufacturer/datasheet review: {shown_mc}{extra_mc}"
            return text if lead else f" | {text}"

        conflict_note = (
            f"; {len(exempt_conflicts)} ref(s) declared exempt in the spec carry a "
            f"verifiable LCSC part on the BOM (spec and BOM disagree)"
            if exempt_conflicts
            else ""
        )
        if mismatches:
            shown = "; ".join(mismatches[:5])
            suffix = f" (and {len(mismatches) - 5} more)" if len(mismatches) > 5 else ""
            return PreflightResult(
                name="bom_lcsc_values",
                status="FAIL",
                message=(
                    f"{len(mismatches)} BOM item(s) assigned an LCSC part "
                    f"whose value or package does not match the BOM row"
                    + conflict_note
                    + maker_note
                ),
                details=f"{shown}{suffix}"
                + self._exempt_suffix(exempt_seen, exempt_conflicts, stale_exempt)
                + _maker_suffix(),
            )

        if not assigned:
            return PreflightResult(
                name="bom_lcsc_values",
                status="OK",
                message="No assigned LCSC parts to validate"
                + (f"; {len(exempt_seen)} declared exempt" if exempt_seen else ""),
                details=self._exempt_suffix(exempt_seen, [], stale_exempt, lead=True),
            )

        verified = assigned - len(unverified)
        against = " and ".join(sorted(sources)) or "no source"
        if header_unverified and self.config.strict_report_source:
            shown = ", ".join(header_unverified[:8])
            n_hdr = len(header_unverified)
            suffix = f" (and {n_hdr - 8} more)" if n_hdr > 8 else ""
            others = len(unverified) - n_hdr
            also = f"; {others} more unverifiable (not in parts cache or offline catalog)"
            return PreflightResult(
                name="bom_lcsc_values",
                status="FAIL",
                message=(
                    f"{n_hdr} pin header/socket part(s): pin count not verifiable "
                    f"(strict preflight){also if others else ''}" + conflict_note + maker_note
                ),
                details=f"pin count not verifiable: {shown}{suffix}"
                + self._exempt_suffix(exempt_seen, exempt_conflicts, stale_exempt)
                + _maker_suffix(),
            )
        if unverified:
            shown = ", ".join(unverified[:8])
            suffix = f" (and {len(unverified) - 8} more)" if len(unverified) > 8 else ""
            not_found = len(unverified) - len(header_unverified)
            why = [
                f"{n} {text}"
                for n, text in (
                    (not_found, "not in parts cache or offline catalog"),
                    (len(header_unverified), "header part(s) with pin count not verifiable"),
                )
                if n
            ]
            reasons = (
                "not in parts cache or offline catalog"
                if not header_unverified
                else "header part(s) with pin count not verifiable"
                if not not_found
                else "; ".join(why)
            )
            return PreflightResult(
                name="bom_lcsc_values",
                status="WARN",
                message=(
                    f"{verified} of {assigned} assigned item(s) verified ({against}); "
                    f"{len(unverified)} unverifiable ({reasons})" + conflict_note + maker_note
                ),
                details=f"unverified: {shown}{suffix}"
                + self._exempt_suffix(exempt_seen, exempt_conflicts, stale_exempt)
                + _maker_suffix(),
            )

        if exempt_conflicts or maker_conflicts:
            # Every value/package checked out, but either the spec declares
            # refs exempt that carry a verifiable LCSC part (issue #8261) or
            # manufacturer/datasheet review items need designer attention
            # (issue #11477): surface as WARN, never FAIL.
            exempt_details = self._exempt_suffix(
                exempt_seen, exempt_conflicts, stale_exempt, lead=True
            )
            return PreflightResult(
                name="bom_lcsc_values",
                status="WARN",
                message=(
                    f"{assigned} of {assigned} assigned item(s) verified against {against}; "
                    f"no LCSC value/package mismatches" + conflict_note + maker_note
                ),
                details=exempt_details + _maker_suffix(lead=not exempt_details),
            )

        return PreflightResult(
            name="bom_lcsc_values",
            status="OK",
            message=(
                f"{assigned} of {assigned} assigned item(s) verified against {against}; "
                f"no LCSC value/package mismatches"
                + (f"; {len(exempt_seen)} declared exempt" if exempt_seen else "")
            ),
            details=self._exempt_suffix(exempt_seen, [], stale_exempt, lead=True),
        )

    def check_bom_lcsc_stock(self) -> PreflightResult:
        """Run the ``bom_lcsc_stock`` check on its own (Issue #8121)."""
        return self._check_bom_lcsc_stock()

    def _check_bom_lcsc_stock(self) -> PreflightResult:
        """Flag assigned LCSC parts whose recorded stock cannot cover the order.

        Required stock per LCSC number is its placements per board (summed
        over references) times ``config.order_boards``.  Read-only like
        :meth:`_check_bom_lcsc_values`: it consults the local parts cache and
        the offline catalog and never touches the network.  Parts in neither
        source are left to ``bom_lcsc_values`` and not repeated here.

        A shortfall on a live-verified observation (``Part.stock_verified``)
        is a FAIL.  On any other observation (stale cache, offline catalog,
        unknown source) it is a WARN -- a legacy cache row with no stock info
        also reads ``stock=0`` -- escalated to FAIL under
        ``strict_report_source`` (``--strict-preflight``).

        The recorded ``data`` also says where the lookups reached on this
        host (``sources``, issue #10386), so a later reader can tell an
        unverified part from a host that had no source to check it against.
        """
        name = "bom_lcsc_stock"
        boards = max(1, int(self.config.order_boards))
        try:
            bom = self._load_bom()
            items = self._items_with_spec_overlay(bom)
        except Exception as e:
            return PreflightResult(name=name, status="WARN", message=f"Could not extract BOM: {e}")

        try:
            cache = self._get_parts_cache()
        except Exception as e:
            return PreflightResult(
                name=name,
                status="WARN",
                message=f"Parts cache unavailable for LCSC stock check: {e}",
            )
        catalog = self._parts_catalog
        if catalog is None:
            catalog = self._default_parts_catalog(cache)

        from .lcsc_value_check import verify_lcsc_assignment

        exemptions = self._spec_exemptions()
        refs_by_lcsc: dict[str, list[str]] = {}
        for item in items:
            if item.is_virtual or item.dnp or not item.lcsc:
                continue
            if item.reference in exemptions and (
                verify_lcsc_assignment(cache, catalog, item.lcsc, "", item.reference).part is None
            ):
                continue  # declared non-LCSC part with an unknown number (issue #8261)
            # An exempt ref with a real, known part still ships it: check its stock.
            refs_by_lcsc.setdefault(item.lcsc, []).append(item.reference)

        if not refs_by_lcsc and not self.config.inventory_covered:
            return PreflightResult(
                name=name,
                status="OK",
                message="No assigned LCSC parts to check stock for",
                data={
                    "order_boards": boards,
                    "inventory_covered": [],
                    "strict": bool(self.config.strict_report_source),
                    "parts": [],
                    "unresolved": [],
                },
            )

        records: list[dict] = []
        unresolved: list[str] = []
        cache_states: set[str] = set()
        catalog_states: set[str] = set()
        for lcsc, refs in sorted(refs_by_lcsc.items()):
            verdict = verify_lcsc_assignment(cache, catalog, lcsc, "", refs[0])
            cache_states.add(verdict.lookups.cache)
            catalog_states.add(verdict.lookups.catalog)
            if verdict.part is None:
                unresolved.append(lcsc)  # not in any source: also reported by bom_lcsc_values
                continue
            part = verdict.part
            age_days = None
            if part.fetched_at is not None:
                now = datetime.now(tz=part.fetched_at.tzinfo)
                age_days = max(0, (now - part.fetched_at).days)
            records.append(
                {
                    "lcsc": lcsc,
                    "refs": sorted(refs),
                    "per_board": len(refs),
                    "min_order": part.min_order,
                    "stock": part.stock,
                    "verified": bool(part.stock_verified),
                    "source": part.stock_source,
                    "age_days": age_days,
                }
            )
        data = {
            "order_boards": boards,
            "inventory_covered": sorted(self.config.inventory_covered),
            "strict": bool(self.config.strict_report_source),
            "parts": records,
            "unresolved": unresolved,
            "sources": {
                LOOKUP_SOURCE_CACHE: summarize_lookup_states(LOOKUP_SOURCE_CACHE, cache_states),
                LOOKUP_SOURCE_CATALOG: summarize_lookup_states(
                    LOOKUP_SOURCE_CATALOG, catalog_states
                ),
            },
        }
        return evaluate_lcsc_stock(
            data,
            boards,
            frozenset(c.upper() for c in self.config.inventory_covered),
            bool(self.config.strict_report_source),
        )

    def _check_bom_footprint_match(self) -> PreflightResult:
        """Check that BOM component count matches PCB footprint count."""
        if self._pcb is None:
            return PreflightResult(
                name="bom_pcb_match",
                status="WARN",
                message="Cannot check BOM/PCB match: PCB not loaded",
            )

        try:
            bom = self._load_bom()
        except Exception as e:
            return PreflightResult(
                name="bom_pcb_match",
                status="WARN",
                message=f"Cannot check BOM/PCB match: {e}",
            )

        # BOM references (non-virtual, non-DNP)
        bom_refs = {item.reference for item in bom.items if not item.is_virtual and not item.dnp}

        # PCB footprint references.  Footprints that declare themselves absent
        # from the BOM (``exclude_from_bom``) or board-only (``board_only``),
        # e.g. fiducials, are intentionally not in the BOM, so they are not
        # orphans.  Only the orphan (PCB-not-BOM) side is relaxed: a BOM ref
        # is matched against *every* footprint, so it never FAILs because of
        # attributes.
        pcb_refs = {fp.reference for fp in self._pcb.footprints}
        orphan_candidates = {
            fp.reference
            for fp in self._pcb.footprints
            if not (fp.exclude_from_bom or "board_only" in fp.attr_flags)
        }

        in_bom_not_pcb = bom_refs - pcb_refs
        in_pcb_not_bom = orphan_candidates - bom_refs

        issues: list[str] = []
        status: Literal["OK", "WARN", "FAIL"] = "OK"

        if in_bom_not_pcb:
            # Unplaced components cannot be assembled -- this is a hard failure
            status = "FAIL"
            refs = ", ".join(sorted(in_bom_not_pcb)[:10])
            issues.append(f"{len(in_bom_not_pcb)} in BOM but not on PCB: {refs}")
        if in_pcb_not_bom:
            # Orphaned footprints may be intentional (mounting holes, test points)
            if status != "FAIL":
                status = "WARN"
            refs = ", ".join(sorted(in_pcb_not_bom)[:10])
            issues.append(f"{len(in_pcb_not_bom)} on PCB but not in BOM: {refs}")

        if issues:
            return PreflightResult(
                name="bom_pcb_match",
                status=status,
                message="BOM/PCB reference mismatch",
                details="; ".join(issues),
            )

        return PreflightResult(
            name="bom_pcb_match",
            status="OK",
            message=f"BOM and PCB references match ({len(bom_refs)} components)",
        )

    def _check_bom_cpl_match(self) -> PreflightResult:
        """Check that BOM references match CPL-eligible PCB footprints.

        The CPL (pick-and-place) file is generated from PCB footprints with
        filtering applied: DNP components, footprints excluded from position
        files, and (when targeting SMT-only assemblers) through-hole
        components are omitted.  This check compares the set of active BOM
        references against the CPL-eligible footprint references so that
        assembly mismatches are caught before export.
        """
        if self._pcb is None:
            return PreflightResult(
                name="bom_cpl_match",
                status="WARN",
                message="Cannot check BOM/CPL match: PCB not loaded",
            )

        try:
            bom = self._load_bom()
        except Exception as e:
            return PreflightResult(
                name="bom_cpl_match",
                status="WARN",
                message=f"Cannot check BOM/CPL match: {e}",
            )

        # BOM references (non-virtual, non-DNP) -- same filter as _check_bom_footprint_match
        bom_refs = {item.reference for item in bom.items if not item.is_virtual and not item.dnp}

        # CPL-eligible footprint references -- mirrors extract_placements() in pnp.py
        cpl_refs = set()
        tht_excluded_refs = set()
        dnp_excluded_refs = set()
        for fp in self._pcb.footprints:
            if getattr(fp, "exclude_from_pos_files", False):
                continue
            if getattr(fp, "dnp", False):
                dnp_excluded_refs.add(fp.reference)
                continue
            if self._exclude_tht and is_through_hole_footprint(fp):
                tht_excluded_refs.add(fp.reference)
                continue
            cpl_refs.add(fp.reference)

        # THT-excluded and DNP-excluded components are expected mismatches
        in_bom_not_cpl = bom_refs - cpl_refs - tht_excluded_refs - dnp_excluded_refs
        in_cpl_not_bom = cpl_refs - bom_refs

        issues: list[str] = []
        if in_bom_not_cpl:
            refs = ", ".join(sorted(in_bom_not_cpl)[:10])
            suffix = f" (and {len(in_bom_not_cpl) - 10} more)" if len(in_bom_not_cpl) > 10 else ""
            issues.append(f"{len(in_bom_not_cpl)} in BOM but not in CPL: {refs}{suffix}")
        if in_cpl_not_bom:
            refs = ", ".join(sorted(in_cpl_not_bom)[:10])
            suffix = f" (and {len(in_cpl_not_bom) - 10} more)" if len(in_cpl_not_bom) > 10 else ""
            issues.append(f"{len(in_cpl_not_bom)} in CPL but not in BOM: {refs}{suffix}")

        if issues:
            return PreflightResult(
                name="bom_cpl_match",
                status="FAIL",
                message="BOM/CPL reference mismatch",
                details="; ".join(issues),
            )

        info_parts = [f"{len(cpl_refs)} components"]
        if tht_excluded_refs:
            info_parts.append(f"{len(tht_excluded_refs)} THT excluded")
        if dnp_excluded_refs:
            info_parts.append(f"{len(dnp_excluded_refs)} DNP excluded")

        return PreflightResult(
            name="bom_cpl_match",
            status="OK",
            message=f"BOM and CPL references match ({', '.join(info_parts)})",
        )

    def _check_drc(self) -> PreflightResult:
        """Check DRC status from a pre-existing report file."""
        report_path = self.config.drc_report_path
        # Issue #7190: only an auto-discovered report must prove it was
        # generated for this PCB's content; an explicit --drc-report is the
        # caller's assertion and stays trusted.
        auto_discovered = report_path is None

        if report_path is None:
            # Try to find a DRC report next to the PCB
            auto_path = self.pcb_path.parent / "drc_report.json"
            if not auto_path.exists():
                auto_path = self.pcb_path.parent / "drc_report.txt"
            if auto_path.exists():
                report_path = auto_path
            else:
                return PreflightResult(
                    name="drc",
                    status="WARN",
                    message="No DRC report found; run kicad-cli or kct check first",
                    details="Use --drc-report to specify a report file, or --skip-drc to skip",
                )

        report_path = Path(report_path)
        if not report_path.exists():
            return PreflightResult(
                name="drc",
                status="WARN",
                message=f"DRC report not found: {report_path}",
            )

        # Issue #6724: an empty report (kicad-cli killed before writing it)
        # parses as zero findings; it is not evidence of a clean DRC.
        if report_path.stat().st_size == 0:
            return PreflightResult(
                name="drc",
                status="WARN",
                message=f"DRC report is empty: {report_path}",
                details="kicad-cli may have been killed or crashed; re-run DRC",
            )

        try:
            from ..drc.report import DRCReport

            report = DRCReport.load(report_path)

            # Issue #7091: a report generated for a different PCB (e.g. the
            # ``*_routed`` sibling's report auto-discovered next to the
            # unrouted board) is not evidence for this board -- treat it like
            # a missing report.
            other = report_source_mismatch(report.pcb_name, self.pcb_path)
            if other is not None:
                return PreflightResult(
                    name="drc",
                    status="FAIL" if self.config.strict_report_source else "WARN",
                    message=f"DRC report is for {other}, not {self.pcb_path.name}",
                    details=(
                        f"{report_path} was generated for another board; re-run DRC "
                        "on this PCB or pass --drc-report"
                    ),
                    drc_report_source=report.report_source,
                )

            # Issue #7153: a kct-check report records the manufacturer/tier
            # whose rules produced it.  A report built for other rules (a
            # board's ``jlcpcb-tier1`` report read by a ``--mfr jlcpcb``
            # run) is not evidence for this run's rule set.
            mfr_mismatch = self._drc_report_manufacturer_mismatch(report)

            error_count = report.error_count
            warning_count = report.warning_count
            # Issue #7091: since #4498 KiCad's ``unconnected_items`` (opens)
            # live outside ``violations``/``error_count``; count the
            # error-severity ones explicitly so an unrouted board FAILs.
            open_errors = report.connectivity_errors()

            if error_count > 0 or open_errors:
                errors = report.errors
                if open_errors:
                    message = (
                        f"DRC has {error_count} error(s), {len(open_errors)} unconnected item(s)"
                    )
                else:
                    message = f"DRC has {error_count} error(s)"
                # List the first few findings from both collections.
                if errors and open_errors:
                    shown = [*errors[:3], *open_errors[:3]]
                else:
                    shown = [*errors, *open_errors][:5]
                details = "; ".join(_describe_drc_finding(v) for v in shown)
                if mfr_mismatch is not None:
                    details = f"{details}; {mfr_mismatch[0]}" if details else mfr_mismatch[0]
                return PreflightResult(
                    name="drc",
                    status="FAIL",
                    message=message,
                    details=details,
                    drc_report_source=report.report_source,
                )

            if mfr_mismatch is not None:
                message, details = mfr_mismatch
                return PreflightResult(
                    name="drc",
                    status="FAIL" if self.config.strict_report_source else "WARN",
                    message=message,
                    details=details,
                    drc_report_source=report.report_source,
                )

            # Issue #7190: a passing verdict counts only when the report is
            # bound to this PCB's content.  Checked here, on the pass branch,
            # so an unbound report with errors still FAILs above.
            if auto_discovered:
                unbound = self._unbound_report_result(
                    "drc", report_path, self.pcb_path, report.pcb_sha256
                )
                if unbound is not None:
                    return replace(unbound, drc_report_source=report.report_source)

            if warning_count > 0:
                return PreflightResult(
                    name="drc",
                    status="WARN",
                    message=f"DRC passed with {warning_count} warning(s)",
                    drc_report_source=report.report_source,
                )

            return PreflightResult(
                name="drc",
                status="OK",
                message="DRC: 0 errors, 0 warnings",
                drc_report_source=report.report_source,
            )
        except Exception as e:
            return PreflightResult(
                name="drc",
                status="WARN",
                message=f"Could not parse DRC report: {e}",
            )

    def _drc_report_manufacturer_mismatch(self, report) -> tuple[str, str] | None:
        """Return ``(message, details)`` when the DRC report's rules differ.

        Compares the report's recorded manufacturer with this run's, both
        resolved to canonical ids.  Capability tiers are NOT folded into
        their fab family: ``jlcpcb-tier1`` and ``jlcpcb`` check different
        rules, so a tier difference is a mismatch (issue #7153).  Reports
        without a recorded manufacturer (kicad-cli) are never a mismatch.
        """
        report_mfr = getattr(report, "manufacturer", None)
        if not report_mfr:
            return None
        from ..manufacturers import canonical_manufacturer_id

        report_id = canonical_manufacturer_id(report_mfr)
        run_id = canonical_manufacturer_id(self.manufacturer)
        if report_id == run_id:
            return None

        message = f"DRC report was generated for {report_id}, not {run_id}"
        parts = [f"its 0-error verdict was computed against {report_id} rules"]
        overrides = getattr(report, "fabrication_overrides", None)
        if overrides:
            option = overrides.get("paid_factory_option")
            note = "it also applied a board fabrication_overrides block"
            if option:
                note += f" ({option})"
            parts.append(note)
        parts.append(
            f"re-run DRC with --mfr {run_id}, or export with --mfr {report_id} to match the report"
        )
        return message, "; ".join(parts)

    def _check_erc(self) -> PreflightResult:
        """Check ERC status from a pre-existing report file."""
        report_path = self.config.erc_report_path
        auto_discovered = report_path is None  # Issue #7190, see _check_drc

        if report_path is None:
            # Try to find an ERC report next to the schematic
            search_dir = self.schematic_path.parent if self.schematic_path else self.pcb_path.parent
            auto_path = search_dir / "erc_report.json"
            if not auto_path.exists():
                auto_path = search_dir / "erc_report.txt"
            if auto_path.exists():
                report_path = auto_path
            else:
                return PreflightResult(
                    name="erc",
                    status="WARN",
                    message="No ERC report found; run kicad-cli first",
                    details="Use --erc-report to specify a report file, or --skip-erc to skip",
                )

        report_path = Path(report_path)
        if not report_path.exists():
            return PreflightResult(
                name="erc",
                status="WARN",
                message=f"ERC report not found: {report_path}",
            )

        # Issue #6724: an empty report (kicad-cli killed before writing it)
        # parses as zero findings; it is not evidence of a clean ERC.
        if report_path.stat().st_size == 0:
            return PreflightResult(
                name="erc",
                status="WARN",
                message=f"ERC report is empty: {report_path}",
                details="kicad-cli may have been killed or crashed; re-run ERC",
            )

        try:
            from ..erc.report import ERCReport

            report = ERCReport.load(report_path)

            # Issue #7091: a report recorded for a different schematic is not
            # evidence for this one.  ``require_suffix`` skips the fallback
            # where ``source_file`` is the report's own path (no ``source``).
            other = report_source_mismatch(
                report.source_file, self.schematic_path, require_suffix=".kicad_sch"
            )
            if other is not None and self.schematic_path is not None:
                return PreflightResult(
                    name="erc",
                    status="FAIL" if self.config.strict_report_source else "WARN",
                    message=f"ERC report is for {other}, not {self.schematic_path.name}",
                    details=(
                        f"{report_path} was generated for another schematic; re-run "
                        "ERC on this schematic or pass --erc-report"
                    ),
                )

            error_count = report.error_count
            warning_count = report.warning_count

            if error_count > 0:
                errors = report.errors
                return PreflightResult(
                    name="erc",
                    status="FAIL",
                    message=f"ERC has {error_count} error(s)",
                    details="; ".join(f"{v.type_str}: {v.description}" for v in errors[:5]),
                )

            # Issue #7190: same pass-branch binding rule as _check_drc.
            if auto_discovered:
                unbound = self._unbound_report_result(
                    "erc",
                    report_path,
                    self._erc_report_schematic(report_path, report.source_file),
                    report.schematic_sha256,
                )
                if unbound is not None:
                    return unbound

            if warning_count > 0:
                return PreflightResult(
                    name="erc",
                    status="WARN",
                    message=f"ERC passed with {warning_count} warning(s)",
                )

            return PreflightResult(
                name="erc",
                status="OK",
                message="ERC: 0 errors, 0 warnings",
            )
        except Exception as e:
            return PreflightResult(
                name="erc",
                status="WARN",
                message=f"Could not parse ERC report: {e}",
            )

    def _erc_report_schematic(self, report_path: Path, recorded_source: str) -> Path | None:
        """The schematic an auto-discovered ERC report should be bound to.

        The configured schematic when known; otherwise the ``.kicad_sch``
        the report names, looked up beside the report.
        """
        if self.schematic_path is not None:
            return Path(self.schematic_path)
        name = re.split(r"[\\/]", (recorded_source or "").strip())[-1]
        if not name.lower().endswith(".kicad_sch"):
            return None
        candidate = report_path.parent / name
        return candidate if candidate.is_file() else None

    def _unbound_report_result(
        self,
        name: str,
        report_path: Path,
        source_path: Path | None,
        recorded_hash: str | None,
    ) -> PreflightResult | None:
        """Downgrade a passing auto-discovered report that is not content-bound.

        Issue #7190: a ``drc_report.json``/``erc_report.json`` found beside
        the board says nothing about which *version* of the board it checked
        (a git checkout resets mtimes).  It may pass the board only when it
        is bound (see :mod:`kicad_tools.drc.report_binding`):

        * ``MISMATCH`` (records a different hash: the file changed since the
          report was generated) is FAIL under ``strict_report_source``, else
          WARN -- the same shape as the #7091/#7153 mismatch returns;
        * ``UNHASHED`` (no hash, no readiness provenance) is WARN even when
          strict, matching #7091's missing-report policy.

        Returns ``None`` when the report is bound.
        """
        from ..drc.report_binding import BindingStatus, binding_status

        status = binding_status(
            report_path, source_path, recorded_hash, hierarchical=(name == "erc")
        )
        if status is BindingStatus.BOUND:
            return None

        label = name.upper()
        # Issue #6532: the details land in committed manifests; never record
        # an absolute host path there.
        from ..cli.check_cmd import portable_report_path

        shown = portable_report_path(report_path)
        if name == "drc":
            target, key, rerun = (
                "PCB",
                "pcb_sha256",
                "re-run kct check --output or pass --drc-report",
            )
        else:
            target, key, rerun = (
                "schematic",
                "schematic_sha256",
                "re-run kct build's ERC step or pass --erc-report",
            )

        if status is BindingStatus.MISMATCH:
            return PreflightResult(
                name=name,
                status="FAIL" if self.config.strict_report_source else "WARN",
                message=(
                    f"{label} report is not bound to this {target} "
                    "(stale: content changed since it was generated)"
                ),
                details=(
                    f"{shown} records a {key} that differs from the current "
                    f"{target}'s; its verdict describes an older version -- {rerun}"
                ),
            )
        return PreflightResult(
            name=name,
            status="WARN",
            message=f"{label} report is not bound to this {target} (unhashed); {rerun}",
            details=(
                f"{shown} records no {key} and no output/readiness.json records it "
                f"as produced from this {target}, so its verdict is not evidence for the "
                f"current {target}"
            ),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _spec_lcsc_refs(self) -> set[str]:
        """Return references whose LCSC will be populated by the spec overlay.

        Preflight (Step 0) inspects a *raw* BOM, but the assembly pipeline
        (Step 1) applies the project ``.kct`` spec overlay before shipping
        the BOM.  This helper mirrors the overlay's ref resolution so that
        ``_check_bom_fields`` can tell which "missing LCSC" items will in
        fact be filled in from the spec, and avoid a false-positive warning
        (issue #3926).

        Only references that both (a) match a spec ``bom_entries`` entry and
        (b) carry a non-empty ``lcsc`` value in that entry are returned --
        an entry with only an MPN does not resolve the LCSC gap.

        The lookup is best-effort: if no spec file is found or it cannot be
        parsed, an empty set is returned so the check falls back to its
        original (warn-on-missing) behaviour.
        """
        try:
            from .bom_spec_overlay import expand_ref_range

            spec, _ = self._load_project_spec()
            if spec is None or not spec.bom_entries:
                return set()

            refs: set[str] = set()
            for entry in spec.bom_entries:
                if not entry.lcsc:
                    continue
                for ref in expand_ref_range(entry.ref):
                    refs.add(ref)
            return refs
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("Spec LCSC resolution failed (ignoring): %s", e)
            return set()

    def _spec_exemptions(self) -> dict[str, tuple[str, str]]:
        """Refs the ``.kct`` spec declares deliberately non-LCSC (issue #8261).

        Best-effort like the overlay: no/invalid spec means no exemptions.
        """
        try:
            from .bom_spec_overlay import declared_exemptions

            spec, _ = self._load_project_spec()
            if spec is None:
                return {}
            return declared_exemptions(spec.bom_entries) if spec.bom_entries else {}
        except Exception as e:
            logger.debug("Spec exemption lookup failed (ignoring): %s", e)
            return {}

    @classmethod
    def _exempt_suffix(
        cls,
        exempt_seen: dict[str, tuple[str, str]],
        conflicts: list[str],
        stale: list[str],
        lead: bool = False,
    ) -> str:
        """Details text for declared exemptions, conflicts and stale refs (#8261)."""
        parts: list[str] = []
        if exempt_seen:
            parts.append(cls._format_exempt(exempt_seen))
        if conflicts:
            parts.append("exempt ref carries a verifiable LCSC part: " + "; ".join(conflicts))
        if stale:
            parts.append("stale exemption (no such ref): " + ", ".join(stale))
        text = " | ".join(parts)
        return text if lead or not text else f" | {text}"

    @staticmethod
    def _format_exempt(exempt_seen: dict[str, tuple[str, str]]) -> str:
        return "exempt (declared): " + "; ".join(
            f"{ref} [{cat}: {why}]" for ref, (cat, why) in sorted(exempt_seen.items())
        )

    def _get_parts_cache(self):
        if self._parts_cache is None:
            from ..parts.cache import PartsCache

            self._parts_cache = PartsCache()
        return self._parts_cache

    def _items_with_spec_overlay(self, bom) -> list:
        """Return copies of ``bom.items`` with the ``.kct`` overlay and CSV merge applied.

        Mirrors the assembly export (issues #7180, #8154) so ``bom_lcsc_values``
        and ``bom_lcsc_stock`` validate the parts the written BOM actually
        carries: schematic fields, then the ``.kct`` LCSC/MPN overlay, then
        LCSC numbers merged from an existing ``bom_<fab>.csv`` in
        ``output_dir``.  Works on copies: the cached BOM other checks read
        (e.g. ``bom_fields``) is left untouched.  Best-effort -- a missing or
        malformed spec/CSV is logged and skipped, matching the export pipeline.
        """
        import copy

        items = [copy.copy(i) for i in bom.items]
        spec_refs: set[str] = set()
        exempt_refs: set[str] = set()
        try:
            from .bom_spec_overlay import (
                apply_spec_overlay,
                declared_exemptions,
                resolved_refs,
            )

            spec, _ = self._load_project_spec()
            if spec and spec.bom_entries:
                spec_refs = resolved_refs(apply_spec_overlay(items, spec.bom_entries))
                exempt_refs = set(declared_exemptions(spec.bom_entries))
        except Exception as e:
            logger.warning("Spec overlay failed in preflight (continuing without): %s", e)

        # Use the same catalogue evidence as assembly export for CSV assignments.
        if self.output_dir is not None:
            try:
                from .assembly import AssemblyConfig
                from .bom_formats import (
                    apply_existing_lcsc_assignments,
                    read_existing_lcsc_assignments,
                )

                cfg = AssemblyConfig()
                if self._merge_lcsc:
                    csv_path = self._merge_lcsc_from or (
                        self.output_dir / cfg.bom_filename.format(manufacturer=self._fab_family)
                    )
                    if csv_path.is_file():
                        existing = read_existing_lcsc_assignments(csv_path)
                        if existing:
                            try:
                                cache = self._get_parts_cache()
                            except Exception as e:
                                logger.debug(
                                    "Parts cache unavailable for CSV-merge validation: %s", e
                                )
                                cache = None
                            apply_existing_lcsc_assignments(
                                [
                                    i
                                    for i in items
                                    if i.reference not in exempt_refs
                                    and not (i.reference in spec_refs and i.mpn and not i.lcsc)
                                ],
                                existing,
                                parts_cache=cache,
                            )
            except Exception as e:
                logger.warning("BOM CSV merge failed in preflight (continuing without): %s", e)
        return items

    def _load_bom(self):
        """Load and cache BOM data.

        Respects the ``bom_source`` setting: when set to ``"pcb"`` or
        ``"auto"`` (with no usable schematic), the BOM is extracted
        from PCB footprints instead of schematic symbols.
        """
        if self._bom is not None:
            return self._bom

        if self._bom_source == "pcb":
            from ..schema.bom import extract_bom_from_pcb

            self._bom = extract_bom_from_pcb(str(self.pcb_path))
            return self._bom

        if self._bom_source == "auto":
            # Try schematic first, fall back to PCB
            if self.schematic_path and self.schematic_path.exists():
                from ..schema.bom import backfill_footprints_from_pcb, extract_bom

                self._bom = extract_bom(str(self.schematic_path))
                # Mirror the BOM CSV pipeline: back-fill blank footprints
                # from the PCB so the schematic-only preflight check sees
                # the same footprint metadata that ships in the BOM CSV.
                # Best-effort -- bom_fields will still flag any real gaps.
                with contextlib.suppress(Exception):
                    backfill_footprints_from_pcb(self._bom.items, self.pcb_path)
            else:
                from ..schema.bom import extract_bom_from_pcb

                self._bom = extract_bom_from_pcb(str(self.pcb_path))
            return self._bom

        # Default: schematic source
        if self.schematic_path is None or not self.schematic_path.exists():
            raise FileNotFoundError("Schematic file not available for BOM extraction")

        from ..schema.bom import backfill_footprints_from_pcb, extract_bom

        self._bom = extract_bom(str(self.schematic_path))
        # Mirror the BOM CSV pipeline: back-fill blank footprints from the
        # PCB so the preflight bom_fields check matches what is actually
        # written to bom_<manufacturer>.csv (spec-overlay-style schematics
        # leave instance-level Footprint properties blank).
        # Best-effort -- bom_fields will still flag any real gaps.
        with contextlib.suppress(Exception):
            backfill_footprints_from_pcb(self._bom.items, self.pcb_path)
        return self._bom

    def _get_manufacturer_limits(self) -> tuple[float, float]:
        """Get max board dimensions for the configured manufacturer.

        Returns:
            Tuple of (max_width_mm, max_height_mm).
        """
        try:
            from ..manufacturers import get_profile

            profile = get_profile(self.manufacturer)
            rules = profile.get_design_rules(layers=2)
            return (rules.max_board_width_mm, rules.max_board_height_mm)
        except Exception:
            # Fall back to generous defaults
            return (400.0, 500.0)
