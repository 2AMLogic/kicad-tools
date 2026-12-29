"""
Base classes for PCB manufacturer profiles.

Provides dataclasses for design rules, assembly capabilities, and
manufacturer profiles that can be used across different fabrication houses.
"""

from __future__ import annotations

import copy
import fnmatch
import math
from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

# Data directory containing YAML configuration files
_DATA_DIR = Path(__file__).parent / "data"


@lru_cache(maxsize=32)
def _parse_yaml(text: str) -> dict[str, Any]:
    """Parse one YAML document once per process, remembered by its text.

    The returned structure is shared with every other caller handed the same
    text, so a caller that passes it on must return a copy, never the object
    itself (Issue #11824).
    """
    try:
        import yaml
    except ImportError as e:
        raise ImportError(
            "PyYAML is required to load manufacturer configurations from YAML. "
            "Install it with: pip install pyyaml  or  pip install kicad-tools[constraints]"
        ) from e

    data: dict[str, Any]
    if hasattr(yaml, "CSafeLoader"):
        data = yaml.load(text, Loader=yaml.CSafeLoader)
    else:
        data = yaml.safe_load(text)
    return data


def _load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML file, with graceful fallback if pyyaml is not installed.

    The file is read on every call and its text parsed only the first time it
    is seen, so a rewritten file is noticed immediately (Issue #11824).
    """
    return _parse_yaml(path.read_text(encoding="utf-8"))


def load_design_rules_from_yaml(manufacturer_id: str) -> dict[str, DesignRules]:
    """
    Load design rules from a YAML configuration file.

    Args:
        manufacturer_id: Manufacturer identifier (e.g., "jlcpcb", "seeed")

    Returns:
        Dict mapping configuration name to DesignRules instance

    Raises:
        FileNotFoundError: If configuration file doesn't exist
        ImportError: If pyyaml is not installed
    """
    yaml_path = _DATA_DIR / f"{manufacturer_id}.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"No configuration file found for manufacturer: {manufacturer_id}")

    data = _load_yaml(yaml_path)
    rules = {}
    # Issue #10803: one process-level finished trace-width tolerance per
    # profile, attached to every stackup config the file defines.
    tolerance = load_trace_width_tolerance(manufacturer_id)
    # DesignRules exposes the lower bound used by ampacity and its receipts.
    lower = tolerance.lower_only() if tolerance is not None else None
    # Issue #11476: one hole-wall copper / bore tolerance declaration per profile.
    barrel_plating = load_barrel_plating(manufacturer_id)

    for config_name, config_data in data.get("design_rules", {}).items():
        config = dict(config_data)
        config.setdefault("trace_width_tolerance", lower)
        config.setdefault("barrel_plating", barrel_plating)
        rules[config_name] = DesignRules(**config)

    return rules


#: Threshold names every DFM table entry must carry (Issue #8839).
DFM_THRESHOLD_NAMES: tuple[str, ...] = (
    "trace_spacing",
    "pad_spacing",
    "annular_ring_via",
    "annular_ring_pth",
    "mask_bridge",
    "tht_smd_spacing",
)


#: Optional threshold names (Issue #10173).  A stackup may omit them; a
#: missing entry means "no recorded evidence" and produces no finding, never an
#: ``incomplete`` verdict.  Parsed with the same mandatory provenance as the
#: required names when present.
#:
#: ``inner_trace_spacing`` (Issue #10925) is the INNER-layer unlike-net spacing
#: floor; ``apply_dfm_floors`` tightens ``min_inner_clearance_mm`` from it and
#: never applies the outer ``trace_spacing`` floor to inner layers or this one
#: to outer layers.  ``same_net_spacing`` is the fab's same-net track spacing
#: ("notch"), recorded with its own label so it is never conflated with the
#: unlike-net gaps the clearance rules measure; no rule enforces it yet.
DFM_OPTIONAL_THRESHOLD_NAMES: tuple[str, ...] = (
    "trace_width",
    "inner_trace_spacing",
    "same_net_spacing",
)

#: Which copper each spacing threshold measures, ``(layer scope, net scope)``.
#: ``trace_spacing`` is the outer-layer floor (Issue #8836 keeps outer and
#: inner spacing separate) and ``inner_trace_spacing`` the inner one; the
#: clearance rules enforce both, and ``pad_spacing``, between different nets,
#: which is why they are labelled ``unlike_net``.  ``same_net_spacing`` is the
#: fab's separate same-net row.  Used to label the check receipt (Issue #10925)
#: so a same-net figure and an unlike-net gap are never read as one number.
DFM_SPACING_SCOPES: dict[str, tuple[str | None, str]] = {
    "trace_spacing": ("outer", "unlike_net"),
    "inner_trace_spacing": ("inner", "unlike_net"),
    "pad_spacing": ("outer", "unlike_net"),
    "same_net_spacing": (None, "same_net"),
}


#: Max |declared - offered| oz still treated as the offered weight (0.434 -> 0.5).
DFM_OZ_SNAP_TOLERANCE = 0.1

#: Smallest reference-designator height (mm) a project may declare for itself
#: (Issue #9448).  0.8 mm is the size the issue asks for and equals the
#: PCBWay/Seeed/FlashPCB silkscreen floor; it is not a legibility threshold for
#: every fab (JLCPCB publishes 1.0 mm, OSHPark 0.762 mm).  A smaller declaration
#: is rejected rather than recorded.
MIN_DECLARED_REFERENCE_HEIGHT_MM = 0.8


def is_valid_declared_reference_height(value: object) -> bool:
    """True for a finite real number >= ``MIN_DECLARED_REFERENCE_HEIGHT_MM``.

    The single definition of a valid ``silkscreen_min_reference_height_mm``
    (Issue #9448), shared by the spec schema, the ``project.kct`` resolver and
    :class:`DesignRules` so they cannot drift.  Booleans, strings, ``nan`` and
    ``inf`` are all invalid (``nan < 0.8`` is False, so a bare bound check
    would let NaN through).
    """
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= MIN_DECLARED_REFERENCE_HEIGHT_MM


@dataclass(frozen=True)
class DfmThreshold:
    """One DFM threshold with its provenance (Issue #8839)."""

    danger_mm: float
    source_url: str
    retrieved: str  # ISO date
    basis: str  # "capability_page" | "observed_jlcdfm"
    warning_mm: float | None = None
    warning_basis: str | None = None  # defaults to ``basis`` when None


@dataclass(frozen=True)
class DfmEntry:
    """Thresholds for one (layers, outer oz, inner oz) stackup.

    ``construction`` (Issue #10925) names the factory construction this entry
    describes (e.g. ``JLC041622-3313``).  Such an entry is resolved ONLY by its
    exact construction id through :meth:`DfmThresholdTable.lookup_construction`
    and never takes part in the weight snap: its ``outer_oz`` / ``inner_oz``
    are the nominal ORDER weights, while the finished inner copper of a heavy
    inner build (0.061 mm = 1.74 oz) is not that weight, and rounding it to the
    nearest offered weight would apply one process's floors to another.  A
    construction entry may omit a threshold whose number has no sourced
    evidence (``unsourced_thresholds``); the profile floor then stands alone.
    """

    key: str
    layers: int
    outer_oz: float
    inner_oz: float
    thresholds: dict[str, DfmThreshold]
    construction: str | None = None

    @property
    def unsourced_thresholds(self) -> tuple[str, ...]:
        """Required threshold names this entry carries no number for."""
        return tuple(n for n in DFM_THRESHOLD_NAMES if n not in self.thresholds)


@dataclass(frozen=True)
class DfmThresholdTable:
    """Versioned per-stackup DFM threshold table for one manufacturer."""

    version: int
    entries: tuple[DfmEntry, ...]

    def lookup(self, layers: int, outer_oz: float, inner_oz: float) -> DfmEntry | None:
        """Lookup that snaps to the fab's offered weights, else ``None``.

        A declared weight within ``DFM_OZ_SNAP_TOLERANCE`` of an offered weight
        matches it (KiCad's stock 0.0152 mm inner copper is 0.434 oz, i.e. the
        fab's 0.5 oz).  A weight the fab does not offer (3 oz, 2.5 oz) never
        falls back to another weight.  Construction entries are skipped here
        (Issue #10925): they resolve only through :meth:`lookup_construction`.
        """
        for e in self.entries:
            if e.construction is not None:
                continue
            if (
                e.layers == layers
                and abs(e.outer_oz - outer_oz) <= DFM_OZ_SNAP_TOLERANCE
                and abs(e.inner_oz - inner_oz) <= DFM_OZ_SNAP_TOLERANCE
            ):
                return e
        return None

    def lookup_construction(self, construction: str, layers: int) -> DfmEntry | None:
        """The entry bound to exactly ``construction`` at ``layers``, else ``None``.

        An exact match on the factory id, never a nearest-weight fallback
        (Issue #10925): the construction's own 1.6 mm nominal thickness and
        every layer dimension were verified before its id reaches here.
        """
        for e in self.entries:
            if e.construction == construction and e.layers == layers:
                return e
        return None


#: Allowed ``basis`` values of a :class:`TraceWidthTolerance` (Issue #10803).
#: ``capability_page`` is the fab's published figure; ``order_confirmed`` is a
#: minimum the fab confirmed for a specific order or trace class.
TRACE_WIDTH_TOLERANCE_BASES: tuple[str, ...] = ("capability_page", "order_confirmed")


@dataclass(frozen=True)
class TraceWidthTolerance:
    """Finished trace-width bounds sharing one source and retrieval date.

    IPC-2221 ampacity is checked against the width drawn in the artwork, but
    the fab etches to a tolerance: JLCPCB publishes +/-20 % on track width,
    so a bar drawn at 5.50 mm may arrive at 4.40 mm. This model carries that
    bound so ``path_ampacity`` can screen a nominal pass against the copper
    the board will actually have. Each declaration has one lower bound and
    can also specify an upper bound for etch and spacing checks.

    Attributes:
        minus_pct: Relative reduction, in percent of the artwork width
            (``20.0`` -> 80 % of nominal). Must lie in ``[0, 100)``.
        minus_mm: Absolute reduction in mm. Never negative.
        min_finished_width_mm: A confirmed finished-width floor in mm. It
            never inflates copper: a segment narrower than the floor falls
            back to ``fallback`` (the process/order tolerance) instead. Nor
            does it make the screen stricter than that fallback: a segment
            at or above the floor is held to the looser of the two.
        source: Where the figure comes from (a capability-page URL or an
            order-confirmation reference). Mandatory.
        basis: One of :data:`TRACE_WIDTH_TOLERANCE_BASES`.
        retrieved: ISO date the source was read. Mandatory.
        label: Optional short name of the fabricator or order, for messages.
        plus_pct: Optional upper increase in percent of the artwork width.
        plus_mm: Optional upper increase in mm, as an alternative to ``plus_pct``.
    """

    source: str
    basis: str
    retrieved: str
    minus_pct: float | None = None
    minus_mm: float | None = None
    min_finished_width_mm: float | None = None
    label: str = ""
    plus_pct: float | None = None
    plus_mm: float | None = None

    def __post_init__(self) -> None:
        """Reject a malformed or unattributed tolerance (fail closed).

        Require provenance, one lower bound and at most one upper bound.
        """
        import math

        bounds = [
            name
            for name in ("minus_pct", "minus_mm", "min_finished_width_mm")
            if getattr(self, name) is not None
        ]
        if len(bounds) != 1:
            raise ValueError(
                "trace_width_tolerance must set exactly one of 'minus_pct', 'minus_mm' "
                f"or 'min_finished_width_mm', got {bounds or 'none'}"
            )
        for name in ("source", "retrieved"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"trace_width_tolerance missing non-empty {name!r}")
        if self.basis not in TRACE_WIDTH_TOLERANCE_BASES:
            raise ValueError(
                f"trace_width_tolerance 'basis' must be one of "
                f"{', '.join(TRACE_WIDTH_TOLERANCE_BASES)}, got {self.basis!r}"
            )

        def _finite(name: str) -> float:
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"trace_width_tolerance {name!r} must be a finite number")
            return float(value)

        if self.minus_pct is not None and not 0.0 <= _finite("minus_pct") < 100.0:
            raise ValueError(
                f"trace_width_tolerance 'minus_pct' must be in [0, 100), got {self.minus_pct}"
            )
        if self.minus_mm is not None and _finite("minus_mm") < 0.0:
            raise ValueError(
                f"trace_width_tolerance 'minus_mm' must not be negative, got {self.minus_mm}"
            )
        if self.min_finished_width_mm is not None and _finite("min_finished_width_mm") <= 0.0:
            raise ValueError(
                "trace_width_tolerance 'min_finished_width_mm' must be positive, "
                f"got {self.min_finished_width_mm}"
            )
        if self.plus_pct is not None and self.plus_mm is not None:
            raise ValueError("trace_width_tolerance may set only one of 'plus_pct' and 'plus_mm'")
        if (upper := self.upper_bound) is not None:
            if _finite(upper) < 0:
                raise ValueError(f"trace_width_tolerance {upper!r} must be nonnegative")
            if date.fromisoformat(self.retrieved).isoformat() != self.retrieved:
                raise ValueError("retrieved must be a YYYY-MM-DD date")

    @property
    def upper_bound(self) -> str | None:
        """Return the declared upper bound form, if the source gives one."""
        if self.plus_pct is not None:
            return "plus_pct"
        return "plus_mm" if self.plus_mm is not None else None

    def lower_only(self) -> TraceWidthTolerance:
        """The declaration used by ampacity, including the source of its lower bound."""
        return self if self.upper_bound is None else replace(self, plus_pct=None, plus_mm=None)

    @property
    def bound(self) -> str:
        """The bound form's name: ``minus_pct``, ``minus_mm`` or ``min_finished_width_mm``."""
        for name in ("minus_pct", "minus_mm", "min_finished_width_mm"):
            if getattr(self, name) is not None:
                return name
        raise AssertionError("TraceWidthTolerance always has exactly one bound")

    def derated_width_mm(
        self, artwork_width_mm: float, *, fallback: TraceWidthTolerance | None = None
    ) -> float:
        """The finished-width lower bound of a trace drawn ``artwork_width_mm`` wide.

        A ``min_finished_width_mm`` floor never inflates copper: a segment
        narrower than the floor is derated by ``fallback`` (the active
        process/order tolerance) instead, or left at its artwork width when
        there is none. At or above the floor both figures are valid lower
        bounds, so the looser one governs and a confirmation can only ever
        relax the screen, never hold a wide trunk to the floor (Issue
        #10835); with no ``fallback``, or one whose own floor does not apply
        to this artwork, the floor alone is the bound. The other two forms
        reduce the artwork width and never return a negative figure.
        :meth:`derated_width_bound` returns the same figure together with the
        tolerance that gave it.
        """
        return self.derated_width_bound(artwork_width_mm, fallback=fallback)[0]

    def derated_width_bound(
        self, artwork_width_mm: float, *, fallback: TraceWidthTolerance | None = None
    ) -> tuple[float, TraceWidthTolerance | None]:
        """:meth:`derated_width_mm`'s figure, and the tolerance whose bound gave it.

        A finding cites the second element, so it names the data a reader has
        to check (Issue #10839). Below a ``min_finished_width_mm`` floor the
        figure is ``fallback``'s, and the fallback governs in turn: through its
        own form or, if it is a floor this segment is below as well, not at
        all. With no fallback the segment keeps its artwork width, which no
        tolerance gave (``None``). At or above the floor the looser of the
        floor and an *applicable* fallback bound governs (Issue #10835); a
        fallback whose governing tolerance is ``None`` is inapplicable here
        and cannot displace the floor. ``minus_pct`` and ``minus_mm`` always
        govern their own figure.
        """
        if self.min_finished_width_mm is not None:
            if artwork_width_mm < self.min_finished_width_mm:
                if fallback is not None:
                    return fallback.derated_width_bound(artwork_width_mm)
                return artwork_width_mm, None
            if fallback is not None:
                fallback_width, fallback_governing = fallback.derated_width_bound(artwork_width_mm)
                if fallback_governing is not None and fallback_width > self.min_finished_width_mm:
                    return fallback_width, fallback_governing
            return self.min_finished_width_mm, self
        if self.minus_pct is not None:
            return max(0.0, artwork_width_mm * (1.0 - self.minus_pct / 100.0)), self
        return max(0.0, artwork_width_mm - float(self.minus_mm or 0.0)), self

    def describe(self) -> str:
        """The bound and its provenance, concisely, for findings and reports."""
        if self.minus_pct is not None:
            bound = f"-{self.minus_pct:g}%"
        elif self.minus_mm is not None:
            bound = f"-{self.minus_mm:g}mm"
        else:
            bound = f"min {self.min_finished_width_mm:g}mm"
        where = self.label or self.basis.replace("_", " ")
        return f"{bound} track-width tolerance ({where}: {self.source}, retrieved {self.retrieved})"

    def to_dict(self) -> dict[str, object]:
        """Serialize the declared bounds and their shared provenance."""
        data: dict[str, object] = {
            self.bound: getattr(self, self.bound),
            "source": self.source,
            "basis": self.basis,
            "retrieved": self.retrieved,
        }
        if self.label:
            data["label"] = self.label
        if (upper := self.upper_bound) is not None:
            data[upper] = getattr(self, upper)
        return data

    @classmethod
    def from_dict(cls, data: object, *, where: str) -> TraceWidthTolerance:
        """Build from a mapping (profile YAML or sidecar JSON), naming ``where`` in errors.

        Unknown keys are rejected so a misspelled bound cannot silently drop
        the tolerance.
        """
        if not isinstance(data, dict):
            raise ValueError(f"{where} must be an object, got {data!r}")
        known = {
            "minus_pct",
            "minus_mm",
            "min_finished_width_mm",
            "plus_pct",
            "plus_mm",
            "source",
            "basis",
            "retrieved",
            "label",
        }
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"{where} has unsupported key(s): {', '.join(unknown)}")

        def _text(name: str) -> str:
            # A missing or non-string value becomes the empty string, which
            # ``__post_init__`` rejects as missing provenance.
            value = data.get(name)
            return value if isinstance(value, str) else ""

        try:
            return cls(
                source=_text("source"),
                basis=_text("basis"),
                retrieved=_text("retrieved"),
                minus_pct=data.get("minus_pct"),
                minus_mm=data.get("minus_mm"),
                min_finished_width_mm=data.get("min_finished_width_mm"),
                label=_text("label"),
                plus_pct=data.get("plus_pct"),
                plus_mm=data.get("plus_mm"),
            )
        except ValueError as e:
            raise ValueError(f"{where}: {e}") from e


def load_trace_width_tolerance(manufacturer_id: str) -> TraceWidthTolerance | None:
    """Load the ``trace_width_tolerance:`` block of a fab's YAML (``None`` if absent).

    A profile without verified tolerance data keeps ``None`` and never
    inherits another fabricator's figure (Issue #10803). A block that is
    present but malformed raises ``ValueError``.
    """
    yaml_path = _DATA_DIR / f"{manufacturer_id}.yaml"
    if not yaml_path.exists():
        return None
    raw = _load_yaml(yaml_path).get("trace_width_tolerance")
    if raw is None:
        return None
    return TraceWidthTolerance.from_dict(raw, where=f"{manufacturer_id} trace_width_tolerance")


#: Allowed ``basis`` values of a :class:`BarrelPlatingSpec` (Issue #11476).
#: ``capability_page`` is the fab's published figure (an *average* unless the
#: page says otherwise); ``order_confirmed`` is a figure the fab confirmed for
#: a specific order.
BARREL_PLATING_BASES: tuple[str, ...] = ("capability_page", "order_confirmed")


@dataclass(frozen=True)
class BarrelPlatingSpec:
    """Plated-hole wall copper and finished-bore tolerance with provenance.

    The path-ampacity screen of a plated barrel (via, plated pad) depends on
    the copper in the hole wall and on the finished bore. A fabricator's
    published hole-wall figure is normally an *average*; only an
    order-confirmed *minimum* bounds the local wall. The model keeps the two
    apart so an average is never treated as a guaranteed minimum (Issue
    #11476).

    Attributes:
        min_wall_um: A confirmed minimum local hole-wall copper in um.
        average_wall_um: A published average hole-wall copper in um. Exactly
            one of the two wall fields is set.
        bore_minus_mm: Lower finished-bore diameter tolerance in mm (``None``
            when the source does not state one). Never negative.
        source: Where the figure comes from. Mandatory.
        basis: One of :data:`BARREL_PLATING_BASES`.
        retrieved: ISO date the source was read. Mandatory.
        label: Optional short name of the fabricator or order, for messages.
    """

    source: str
    basis: str
    retrieved: str
    min_wall_um: float | None = None
    average_wall_um: float | None = None
    bore_minus_mm: float | None = None
    label: str = ""

    def __post_init__(self) -> None:
        """Reject a malformed or unattributed declaration (fail closed)."""
        walls = [
            name for name in ("min_wall_um", "average_wall_um") if getattr(self, name) is not None
        ]
        if len(walls) != 1:
            raise ValueError(
                "barrel_plating must set exactly one of 'min_wall_um' or "
                f"'average_wall_um', got {walls or 'none'}"
            )
        for name in ("source", "retrieved"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"barrel_plating missing non-empty {name!r}")
        if self.basis not in BARREL_PLATING_BASES:
            raise ValueError(
                f"barrel_plating 'basis' must be one of "
                f"{', '.join(BARREL_PLATING_BASES)}, got {self.basis!r}"
            )
        try:
            valid_date = date.fromisoformat(self.retrieved).isoformat() == self.retrieved
        except ValueError:
            valid_date = False
        if not valid_date:
            raise ValueError("barrel_plating 'retrieved' must be a YYYY-MM-DD date")

        def _finite(name: str) -> float:
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"barrel_plating {name!r} must be a finite number")
            return float(value)

        wall_name = walls[0]
        if _finite(wall_name) <= 0.0:
            raise ValueError(
                f"barrel_plating {wall_name!r} must be positive, got {getattr(self, wall_name)}"
            )
        if self.bore_minus_mm is not None and _finite("bore_minus_mm") < 0.0:
            raise ValueError(
                f"barrel_plating 'bore_minus_mm' must not be negative, got {self.bore_minus_mm}"
            )

    @property
    def wall_kind(self) -> str:
        """``"minimum"`` for ``min_wall_um``, ``"average"`` for ``average_wall_um``."""
        return "minimum" if self.min_wall_um is not None else "average"

    @property
    def wall_um(self) -> float:
        """The declared hole-wall copper thickness in um."""
        value = self.min_wall_um if self.min_wall_um is not None else self.average_wall_um
        assert value is not None  # enforced by __post_init__
        return float(value)

    @property
    def plating_mm(self) -> float:
        """The declared hole-wall copper thickness in mm."""
        return self.wall_um / 1000.0

    @property
    def guarantee(self) -> str:
        """``"confirmed_minimum"`` for a minimum wall, ``"unknown"`` for an average."""
        return "confirmed_minimum" if self.min_wall_um is not None else "unknown"

    def describe(self) -> str:
        """The wall figure and its provenance, concisely, for findings and reports."""
        where = self.label or self.basis.replace("_", " ")
        return (
            f"{self.wall_um:g}um {self.wall_kind} hole-wall copper "
            f"({where}: {self.source}, retrieved {self.retrieved})"
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize the declared figures and their provenance."""
        data: dict[str, object] = {}
        if self.min_wall_um is not None:
            data["min_wall_um"] = self.min_wall_um
        else:
            data["average_wall_um"] = self.average_wall_um
        if self.bore_minus_mm is not None:
            data["bore_minus_mm"] = self.bore_minus_mm
        data["source"] = self.source
        data["basis"] = self.basis
        data["retrieved"] = self.retrieved
        if self.label:
            data["label"] = self.label
        return data

    @classmethod
    def from_dict(cls, data: object, *, where: str) -> BarrelPlatingSpec:
        """Build from a mapping (profile YAML or sidecar JSON), naming ``where`` in errors.

        Unknown keys are rejected so a misspelled field cannot silently drop
        the declaration.
        """
        if not isinstance(data, dict):
            raise ValueError(f"{where} must be an object, got {data!r}")
        known = {
            "min_wall_um",
            "average_wall_um",
            "bore_minus_mm",
            "source",
            "basis",
            "retrieved",
            "label",
        }
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"{where} has unsupported key(s): {', '.join(unknown)}")

        def _text(name: str) -> str:
            value = data.get(name)
            return value if isinstance(value, str) else ""

        try:
            return cls(
                source=_text("source"),
                basis=_text("basis"),
                retrieved=_text("retrieved"),
                min_wall_um=data.get("min_wall_um"),
                average_wall_um=data.get("average_wall_um"),
                bore_minus_mm=data.get("bore_minus_mm"),
                label=_text("label"),
            )
        except ValueError as e:
            raise ValueError(f"{where}: {e}") from e


def load_barrel_plating(manufacturer_id: str) -> BarrelPlatingSpec | None:
    """Load the ``barrel_plating:`` block of a fab's YAML (``None`` if absent).

    A profile without verified hole-wall data keeps ``None`` and never
    inherits another fabricator's figure (Issue #11476). A block that is
    present but malformed raises ``ValueError``.
    """
    yaml_path = _DATA_DIR / f"{manufacturer_id}.yaml"
    if not yaml_path.exists():
        return None
    raw = _load_yaml(yaml_path).get("barrel_plating")
    if raw is None:
        return None
    return BarrelPlatingSpec.from_dict(raw, where=f"{manufacturer_id} barrel_plating")


#: Ordered board-outline processes a fab may publish a dimension tolerance for
#: (Issue #10929).  ``cnc_regular`` / ``cnc_precision`` are routed profiles at
#: the fab's regular and high precision; ``vcut`` is a V-scored edge.
OUTLINE_PROCESSES: tuple[str, ...] = ("cnc_regular", "cnc_precision", "vcut")

#: Allowed ``basis`` values of an :class:`OutlineTolerance` (Issue #10929).
OUTLINE_TOLERANCE_BASES: tuple[str, ...] = ("capability_page", "order_confirmed")


@dataclass(frozen=True)
class OutlineTolerance:
    """The outline dimension tolerance published for one ordering process.

    JLCPCB's capability page gives *overall board dimension* tolerances per
    process -- ``+/-0.2 mm`` regular and ``+/-0.1 mm`` high-precision CNC
    routing, ``+/-0.4 mm`` V-scoring -- not a copper-to-outline registration
    spec. The creepage census turns one into an inward edge displacement only
    through a recorded assumption, so the published figure is kept apart from
    the displacement it produces (``OutlineUncertainty`` in the creepage
    engine).

    Attributes:
        process: One of :data:`OUTLINE_PROCESSES`.
        dimensional_tolerance_mm: The published ``+/-T`` in mm (``T >= 0``).
        source: Where the figure comes from (a capability-page URL or an
            order-confirmation reference). Mandatory.
        basis: One of :data:`OUTLINE_TOLERANCE_BASES`.
        retrieved: ISO date the source was read. Mandatory.
    """

    process: str
    dimensional_tolerance_mm: float
    source: str
    basis: str
    retrieved: str

    def __post_init__(self) -> None:
        """Reject a malformed or unattributed tolerance (fail closed)."""
        if self.process not in OUTLINE_PROCESSES:
            raise ValueError(
                f"outline_tolerance process must be one of {', '.join(OUTLINE_PROCESSES)}, "
                f"got {self.process!r}"
            )
        for name in ("source", "retrieved"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"outline_tolerance {self.process!r} missing non-empty {name!r}")
        if self.basis not in OUTLINE_TOLERANCE_BASES:
            raise ValueError(
                f"outline_tolerance 'basis' must be one of "
                f"{', '.join(OUTLINE_TOLERANCE_BASES)}, got {self.basis!r}"
            )
        value = self.dimensional_tolerance_mm
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(
                f"outline_tolerance {self.process!r} 'dimensional_tolerance_mm' must be a "
                "finite number"
            )
        if value < 0.0:
            raise ValueError(
                f"outline_tolerance {self.process!r} 'dimensional_tolerance_mm' must not be "
                f"negative, got {value}"
            )
        if date.fromisoformat(self.retrieved).isoformat() != self.retrieved:
            raise ValueError("retrieved must be a YYYY-MM-DD date")

    def to_dict(self) -> dict[str, object]:
        """Serialize the published figure and its provenance."""
        return {
            "process": self.process,
            "dimensional_tolerance_mm": self.dimensional_tolerance_mm,
            "basis": self.basis,
            "source": self.source,
            "retrieved": self.retrieved,
        }

    @classmethod
    def from_dict(cls, process: str, data: object, *, where: str) -> OutlineTolerance:
        """Build from a mapping (profile YAML), naming ``where`` in errors.

        Unknown keys are rejected so a misspelled field cannot silently drop
        the tolerance.
        """
        if not isinstance(data, dict):
            raise ValueError(f"{where} must be an object, got {data!r}")
        known = {"dimensional_tolerance_mm", "basis", "source", "retrieved"}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"{where} has unsupported key(s): {', '.join(unknown)}")

        def _text(name: str) -> str:
            value = data.get(name)
            return value if isinstance(value, str) else ""

        value = data.get("dimensional_tolerance_mm")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: 'dimensional_tolerance_mm' must be a finite number")
        try:
            return cls(
                process=process,
                dimensional_tolerance_mm=value,
                basis=_text("basis"),
                source=_text("source"),
                retrieved=_text("retrieved"),
            )
        except ValueError as e:
            raise ValueError(f"{where}: {e}") from e


def load_outline_tolerances(manufacturer_id: str) -> dict[str, OutlineTolerance] | None:
    """Load the ``outline_tolerances:`` block of a fab's YAML (``None`` if absent).

    Returns one :class:`OutlineTolerance` per ordered process. A profile
    without verified outline data keeps ``None`` and never inherits another
    fabricator's figure. A block that is present but malformed raises
    ``ValueError``.
    """
    yaml_path = _DATA_DIR / f"{manufacturer_id}.yaml"
    if not yaml_path.exists():
        return None
    raw = _load_yaml(yaml_path).get("outline_tolerances")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{manufacturer_id} outline_tolerances must be a mapping keyed by process")
    return {
        process: OutlineTolerance.from_dict(
            process, entry, where=f"{manufacturer_id} outline_tolerances.{process}"
        )
        for process, entry in raw.items()
    }


def load_dfm_thresholds(manufacturer_id: str) -> DfmThresholdTable | None:
    """Load the ``dfm_thresholds:`` section of a fab's YAML (None if absent).

    Raises ``ValueError`` if an entry lacks a threshold name, a ``source_url``
    or a ``retrieved`` date: provenance is mandatory per number.  The one
    exception is a ``construction:`` entry (Issue #10925), which may omit a
    required name whose number has no sourced evidence; it is then reported as
    unsourced rather than filled from a neighbouring stackup.
    """
    yaml_path = _DATA_DIR / f"{manufacturer_id}.yaml"
    if not yaml_path.exists():
        return None
    section = _load_yaml(yaml_path).get("dfm_thresholds")
    if not section:
        return None
    entries = []
    for key, raw in section.get("entries", {}).items():
        construction = raw.get("construction")
        ths: dict[str, DfmThreshold] = {}
        for name in DFM_THRESHOLD_NAMES + DFM_OPTIONAL_THRESHOLD_NAMES:
            t = (raw.get("thresholds") or {}).get(name)
            if t is None:
                if name in DFM_OPTIONAL_THRESHOLD_NAMES or construction is not None:
                    continue
                raise ValueError(f"{manufacturer_id} dfm_thresholds[{key}] missing '{name}'")
            for req in ("source_url", "retrieved", "danger_mm", "basis"):
                if not t.get(req):
                    raise ValueError(
                        f"{manufacturer_id} dfm_thresholds[{key}].{name} missing {req}"
                    )
            ths[name] = DfmThreshold(
                danger_mm=float(t["danger_mm"]),
                warning_mm=None if t.get("warning_mm") is None else float(t["warning_mm"]),
                source_url=str(t["source_url"]),
                retrieved=str(t["retrieved"]),
                basis=str(t["basis"]),
                warning_basis=t.get("warning_basis"),
            )
        entries.append(
            DfmEntry(
                key=key,
                layers=int(raw["layers"]),
                outer_oz=float(raw["outer_oz"]),
                inner_oz=float(raw["inner_oz"]),
                thresholds=ths,
                construction=None if construction is None else str(construction),
            )
        )
    seen: set[tuple[str, int]] = set()
    for e in entries:
        if e.construction is None:
            continue
        if not e.construction:
            raise ValueError(f"{manufacturer_id} dfm_thresholds[{e.key}] has an empty construction")
        if (e.construction, e.layers) in seen:
            raise ValueError(
                f"{manufacturer_id} dfm_thresholds: construction {e.construction} "
                f"is bound to more than one {e.layers}-layer entry"
            )
        seen.add((e.construction, e.layers))
    return DfmThresholdTable(version=int(section["version"]), entries=tuple(entries))


def load_capability_flags(manufacturer_id: str) -> dict[str, Any]:
    """Load the profile-level ``capabilities:`` mapping from a fab's YAML.

    Returns an empty dict when the file or the key is absent.
    """
    yaml_path = _DATA_DIR / f"{manufacturer_id}.yaml"
    if not yaml_path.exists():
        return {}
    capabilities = dict(_load_yaml(yaml_path).get("capabilities") or {})
    return copy.deepcopy(capabilities)


@dataclass
class FileNamingConvention:
    """Output file naming rules for a manufacturer."""

    bom_filename: str = "bom_{manufacturer}.csv"
    pnp_filename: str = "cpl_{manufacturer}.csv"
    gerber_zip_name: str = "gerbers.zip"


def _rotation_tables(manufacturer_id: str) -> dict[str, Any]:
    path = _DATA_DIR / f"{manufacturer_id}_rotations.yaml"
    return _load_yaml(path) if path.exists() else {}


def load_catalog_rotation_corrections(manufacturer_id: str) -> dict[str, dict[str, float]]:
    """Previewed offsets by catalog part and KiCad footprint pattern."""
    catalog = _rotation_tables(manufacturer_id).get("catalog_rotation_corrections", {})
    return {
        part: {pattern: float(degrees) for pattern, degrees in rows.items()}
        for part, rows in catalog.items()
    }


def load_rotation_corrections(manufacturer_id: str) -> dict[str, float]:
    """Load rotation corrections from a YAML data file.

    Args:
        manufacturer_id: Manufacturer identifier (e.g., "jlcpcb")

    Returns:
        Dict mapping footprint glob pattern to rotation offset in degrees.
        Empty dict if no rotation corrections file exists.
    """
    return dict(_rotation_tables(manufacturer_id).get("rotation_corrections", {}))


def match_rotation_correction(
    footprint: str,
    corrections: dict[str, float],
) -> float:
    """Find the rotation correction for a footprint using glob matching.

    Patterns are matched using :func:`fnmatch.fnmatch` so that entries
    like ``SOT-23*`` match ``SOT-23``, ``SOT-23-3``, etc.
    Match the full identifier first so library-specific overrides retain
    precedence. If none matches, try the package name after the library
    separator, allowing the same preset to handle KiCad-qualified names.

    Args:
        footprint: Footprint name to match (e.g. ``SOT-23-3``)
        corrections: Dict mapping glob pattern to rotation degrees

    Returns:
        Rotation correction in degrees, or ``0.0`` if no match.
    """
    for pattern, offset in corrections.items():
        if fnmatch.fnmatch(footprint, pattern):
            return float(offset)
    if ":" in footprint:
        package = footprint.split(":", 1)[1]
        for pattern, offset in corrections.items():
            if fnmatch.fnmatch(package, pattern):
                return float(offset)
    return 0.0


class UnsupportedCopperWeightError(ValueError):
    """The profile has no floor table entry for the requested copper weight."""


#: Pair classes of the drill-to-drill (hole-to-hole) rule (Issue #11983).
#: ``HOLE_PAIR_OTHER`` is every pair without its own figure: via-to-pad, and
#: any pair involving a micro / blind / buried via, a slotted drill, or a
#: hole whose class cannot be established.
HOLE_PAIR_VIA = "via-to-via"
HOLE_PAIR_PAD = "pad-to-pad"
HOLE_PAIR_OTHER = "unspecified pair"

#: ``source`` values of :func:`hole_to_hole_requirement`.
HOLE_SPACING_CAPABILITY = "manufacturer capability"
HOLE_SPACING_BOARD_RULE = "board override"
HOLE_SPACING_FALLBACK = "conservative fallback"

#: The profile-wide hole-to-hole design margin.  A scalar that differs from it
#: was chosen deliberately (a board override), so it is honoured as such.
DEFAULT_HOLE_TO_HOLE_MM = 0.5


@dataclass
class DesignRules:
    """PCB design constraints for a specific layer count and copper weight."""

    # Trace constraints
    min_trace_width_mm: float
    min_clearance_mm: float

    # Via constraints
    min_via_drill_mm: float
    min_via_diameter_mm: float
    min_annular_ring_mm: float

    # Hole constraints
    min_hole_diameter_mm: float = 0.3
    max_hole_diameter_mm: float = 6.3

    # Edge constraints
    min_copper_to_edge_mm: float = 0.3
    min_hole_to_edge_mm: float = 0.5

    # Copper clearance to a V-score line (Issue #6177).  Distinct from
    # ``min_copper_to_edge_mm``, which is for routed (milled) edges: the
    # scoring blade cuts a V on both faces and fabs ask for more room.
    # ``None`` means the fab publishes no V-score figure; consumers fall back
    # to :data:`kicad_tools.manufacturers.vscore.UNSOURCED_VSCORE_CLEARANCE_MM`
    # and report the value as unsourced.  Every set value must cite the fab's
    # published capability page in the profile YAML.
    min_copper_to_vscore_mm: float | None = None

    # Hole-to-hole (drill-to-drill) edge-to-edge spacing.  This is distinct
    # from ``min_hole_to_edge_mm`` (hole-to-board-edge) and from
    # ``min_clearance_mm`` (copper trace/space).  Canonical fab value is
    # 0.5 mm (matches the explain spec and the placement collision check).
    min_hole_to_hole_mm: float = 0.5

    # Silkscreen constraints
    min_silkscreen_width_mm: float = 0.15
    min_silkscreen_height_mm: float = 0.8
    # Project-declared reference-designator height (Issue #9448).  ``None``
    # (the default) means no declaration: designators are held to the fab's
    # ``min_silkscreen_height_mm`` like every other silk text.  Set from the
    # project spec (``requirements.manufacturing.silkscreen_min_reference_height_mm``),
    # never from a fab profile.  Only ever relaxes the designator floor; see
    # :attr:`min_silkscreen_reference_height_mm`.
    declared_reference_height_mm: float | None = None

    # Solder mask
    min_solder_mask_dam_mm: float = 0.1
    min_solder_mask_clearance_mm: float = 0.05

    # Optional process-specific clearances; None preserves legacy profiles.
    min_silk_to_pad_clearance_mm: float | None = None
    # Silk-to-drilled-hole clearance (Issue #9797).  ``None`` (the default)
    # keeps the legacy behaviour: the shared ``SILK_HOLE_CLEARANCE_MM``
    # overlap threshold of the ``silk_hole_overlap`` rule, which every
    # hole-clearing tool falls back to.  A profile that publishes a real fab
    # figure (e.g. the #9421 stackup measurements) sets it so
    # ``legalize_silk`` clips silk to the fab's value instead.
    min_silk_to_hole_clearance_mm: float | None = None
    # Two-tier silk-to-pad bands (Issue #8844): error at/below ``danger``,
    # warning at/below ``warning``.  None keeps the single-tier legacy
    # behaviour driven by ``min_silk_to_pad_clearance_mm``.
    silk_to_pad_danger_mm: float | None = None
    silk_to_pad_warning_mm: float | None = None
    # Operator ruling 2026-11-20 (#9795, Issue #9798): under the jlcpcb
    # profiles these silk categories grade as errors instead of warnings.
    # Each flag is independent and defaults to off, so every other profile
    # keeps the legacy warning grading.
    #
    # ``silk_exposed_copper_is_error`` drives ``silk_over_copper`` /
    # ``silkscreen_over_pad`` (silk on exposed copper: pads and mask
    # openings).  Silk over a *via* is never an error (``info`` at most
    # under this flag), per the same ruling.
    silk_exposed_copper_is_error: bool = False
    # ``silk_minimums_are_error`` drives ``silkscreen_line_width`` /
    # ``silkscreen_text_height`` / ``silkscreen_text_thickness`` (silk line
    # or text stroke below the fab minimum).
    silk_minimums_are_error: bool = False
    # ``silk_under_body_is_error`` drives ``silk_ref_obscured`` and
    # ``silk_under_body`` (silk hidden under a component body).
    silk_under_body_is_error: bool = False
    min_smd_pad_clearance_mm: float | None = None
    min_pth_hole_to_track_mm: float | None = None
    min_inner_pth_hole_to_copper_mm: float | None = None

    # Inner-layer copper clearance floor (Issue #8836).  ``min_clearance_mm`` is
    # the OUTER-layer floor (it scales with outer copper weight); when inner
    # copper is lighter the fab's inner floor is looser.  ``None`` means the
    # same floor applies to every copper layer.
    min_inner_clearance_mm: float | None = None

    # Pad constraints
    min_pad_size_mm: float = 0.25

    # Board specifications
    board_thickness_mm: float = 1.6
    outer_copper_oz: float = 1.0
    inner_copper_oz: float = 0.5

    # Maximum board dimensions (defaults based on common manufacturer limits)
    max_board_width_mm: float = 400.0
    max_board_height_mm: float = 500.0

    # Capability flags
    #
    # ``via_in_pad_supported`` mirrors the router's
    # ``MfrLimits.via_in_pad_supported`` (see
    # ``src/kicad_tools/router/mfr_limits.py``).  When ``False``, the
    # validate-side ``via_in_pad`` DRC rule flags any via whose drill
    # circle is fully contained within an SMD pad on the same net.
    # When ``True``, the manufacturer offers epoxy-filled and plated-over
    # via-in-pad processing (e.g., JLCPCB Capability Plus / Tier 1,
    # PCBWay), so the rule is suppressed.
    #
    # NOTE: KiCad's ``.kicad_dru`` format has no native via-in-pad rule,
    # so ``dru_generator.py`` does NOT translate this field.  Enforcement
    # lives entirely in the pure-Python ``DRCChecker.check_via_in_pad``.
    via_in_pad_supported: bool = False

    # Issue #5009: ``via_in_pad_supported`` is a bare capability flag --
    # it says the manufacturer offers via-in-pad *somewhere* in its
    # catalog, with no attached drill range, layer-count floor, annular
    # ring floor, or filled/capped requirement.  ``via_in_pad_process_id``
    # is a key into
    # ``kicad_tools.manufacturers.fabrication_process.FABRICATION_PROCESSES``
    # naming the SPECIFIC, orderable process this layer/copper
    # configuration is eligible for (e.g. ``"jlcpcb-tier1-pofv-4l"`` for
    # JLCPCB Capability Plus's 4+ layer Plated-Over Filled Via process).
    # ``None`` means no real published process is modeled for this
    # configuration -- this is deliberately the case for JLCPCB Capability
    # Plus's 2-layer configs even though ``via_in_pad_supported`` is
    # ``True`` there (Capability Plus is a 2-layer-orderable tier, but its
    # via-in-pad-specific POFV process itself requires 4+ layers).  The
    # ``via_in_pad`` DRC rule treats "supported but no process id" as a
    # DISTINCT failure from "not supported": a bare capability flag with
    # no attached process must not suppress a via-in-pad finding.
    via_in_pad_process_id: str | None = None

    # Issue #6518: via-type capabilities.  ``blind_buried_vias_supported``
    # covers ``(via blind ...)`` and ``(via buried ...)`` (sequential
    # lamination / controlled-depth drilling); ``micro_vias_supported``
    # covers ``(via micro ...)`` (laser-drilled HDI microvias).  The
    # ``via_type_unsupported`` DRC rule
    # (:mod:`kicad_tools.validate.rules.via_type_capability`) errors on every
    # via whose type the profile lacks.  Default ``False`` fails closed: set
    # ``true`` in a profile YAML only with a cited, dated source from the
    # fab's published capability page.
    blind_buried_vias_supported: bool = False
    micro_vias_supported: bool = False

    # Plated component pads can require wider rings than vias. None keeps
    # existing profiles' shared annular-ring behavior.
    min_pth_annular_ring_mm: float | None = None

    # Two-tier THT/anchor-via to SMD-pad spacing bands (Issues #8843, #9421, #10172):
    # error strictly below ``danger``, warning strictly below ``warning``.
    # None uses the rule's calibrated defaults. New fields go at the end to
    # preserve the public constructor's positional arguments.
    tht_smd_danger_mm: float | None = None
    tht_smd_warning_mm: float | None = None
    # Appended last to preserve positional constructor order.
    # Advisory below the outer-track width graded Good on the reported board
    # (Issue #10173). The exact stackup's optional ``trace_width`` threshold
    # supplies this value. Without one, only the published width floor applies.
    trace_width_warning_mm: float | None = None

    # A configured band grades silk on plated/non-plated component drills
    # as errors and silk on via drills as informational (#9033). None keeps
    # the existing advisory grade. JLCPCB's configured 0.0 mm detects overlap.
    silk_to_hole_danger_mm: float | None = None

    # Appended last to preserve positional constructor order. The fab's
    # finished trace-width lower bound with its provenance (Issue #10803),
    # read from the profile YAML's top-level ``trace_width_tolerance`` block.
    # ``None`` means no tolerance data is recorded for this fab: path ampacity
    # is checked at nominal artwork width only and says so.
    trace_width_tolerance: TraceWidthTolerance | None = None
    # Overall plated slot length divided by tool diameter. None leaves slots ungraded.
    min_plated_slot_length_width_ratio: float | None = None
    # Wire anchors are vias that get soldered; a profile whose via floor is too
    # thin for that sets this (Issue #11982). ``None`` keeps the via floor.
    # Keyword-only, so it takes no positional constructor slot.
    min_wire_anchor_annular_ring_mm: float | None = field(default=None, kw_only=True)

    # Appended last to preserve positional constructor order (Issue #11476).
    # Plated-hole wall copper and finished-bore tolerance with provenance, read
    # from the profile YAML's top-level ``barrel_plating`` block. ``None``
    # means no wall data is recorded for this fab: barrel screening keeps the
    # explicit 20 um model default and marks the guarantee unknown.
    barrel_plating: BarrelPlatingSpec | None = None
    # Appended last to preserve positional constructor order (Issue #11608).
    # Warning band edge of the fab-view ``annular_ring`` rule for vias. The
    # exact stackup's ``annular_ring_via`` ``warning_mm`` supplies it (the
    # edge JLCDFM was observed to grade Warning). ``None`` means no band is
    # recorded: only the danger floor applies, so no via warning is emitted.
    annular_ring_via_warning_mm: float | None = None
    # Appended last to preserve positional constructor order (Issue #11983).
    # Published fab spacing for one specific hole pair class, edge to edge:
    # two ordinary through vias, and two round plated through-hole pad drills.
    # ``None`` (every fab without a cited figure) means the pair is held to
    # ``min_hole_to_hole_mm``.  Read them through
    # :func:`hole_to_hole_requirement`, never directly: the scalar still
    # governs unspecified pairs and can raise these.
    min_via_hole_to_hole_mm: float | None = None
    min_pad_hole_to_hole_mm: float | None = None
    # Set by ``apply_fabrication_overrides`` when a board override assigned
    # ``min_hole_to_hole_mm``, so an explicit 0.5 mm is told apart from the
    # untouched profile default.
    hole_to_hole_overridden: bool = False

    def __post_init__(self) -> None:
        """Enforce ``min_inner_clearance_mm <= min_clearance_mm`` (Issue #9113).

        The inner floor models lighter inner copper, so it is never stricter
        than the outer floor.  The project DRU generator's skip predicates
        (the class arm and ``_zone_clearance_floor``) rely on that ordering:
        with an inverted profile they would treat an outer-layer authored
        clearance as redundant while no rule protects it.  Checking here,
        rather than in the YAML loader, also covers ``dataclasses.replace``
        and hand-built profiles.
        """
        ratio = self.min_plated_slot_length_width_ratio
        if ratio is not None and (not math.isfinite(ratio) or ratio < 1):
            raise ValueError("min_plated_slot_length_width_ratio must be finite and at least 1")
        inner = self.min_inner_clearance_mm
        if inner is not None and inner > self.min_clearance_mm:
            raise ValueError(
                f"min_inner_clearance_mm ({inner}) must not exceed "
                f"min_clearance_mm ({self.min_clearance_mm}): the inner-layer "
                "floor is the looser one (lighter inner copper)"
            )

    @property
    def min_silkscreen_reference_height_mm(self) -> float:
        """Height floor for reference designators (Issue #9448).

        The fab floor ``min_silkscreen_height_mm`` unless the project declared
        a smaller ``declared_reference_height_mm``.  A declaration larger than
        the fab floor is ignored: it can only relax the designator floor, never
        tighten it.  Labels and board text always keep the fab floor.
        """
        declared = self.declared_reference_height_mm
        if declared is None or not is_valid_declared_reference_height(declared):
            return self.min_silkscreen_height_mm
        return min(declared, self.min_silkscreen_height_mm)

    @property
    def has_reference_height_deviation(self) -> bool:
        """True when a declaration actually relaxes the designator floor."""
        return self.min_silkscreen_reference_height_mm < self.min_silkscreen_height_mm

    @property
    def min_trace_width_mil(self) -> float:
        """Trace width in mils (thousandths of an inch)."""
        return self.min_trace_width_mm / 0.0254

    @property
    def min_clearance_mil(self) -> float:
        """Clearance in mils."""
        return self.min_clearance_mm / 0.0254

    @property
    def wire_anchor_annular_ring_mm(self) -> float:
        """Ring floor for a hand-soldered wire-anchor via (``kct reinforce``)."""
        if self.min_wire_anchor_annular_ring_mm is not None:
            return self.min_wire_anchor_annular_ring_mm
        return self.min_annular_ring_mm

    def with_trace_width_advisory(self, entry: DfmEntry | None) -> DesignRules:
        """Bind the optional outer-track warning to this exact DFM stackup."""
        threshold = entry.thresholds.get("trace_width") if entry is not None else None
        warning = threshold.warning_mm if threshold is not None else None
        if self.trace_width_warning_mm == warning:
            return self
        return replace(self, trace_width_warning_mm=warning)

    def with_annular_ring_via_advisory(self, entry: DfmEntry | None) -> DesignRules:
        """Bind the via annular-ring warning edge to this exact DFM stackup (Issue #11608).

        Like :meth:`with_trace_width_advisory`, the edge follows the entry
        exactly: a stackup entry that carries no ``annular_ring_via``
        ``warning_mm`` -- or no entry at all -- clears it, so a band observed on
        one stackup is never carried to another.
        """
        threshold = entry.thresholds.get("annular_ring_via") if entry is not None else None
        warning = threshold.warning_mm if threshold is not None else None
        if self.annular_ring_via_warning_mm == warning:
            return self
        return replace(self, annular_ring_via_warning_mm=warning)

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization."""
        return {
            "min_trace_width_mm": self.min_trace_width_mm,
            "min_clearance_mm": self.min_clearance_mm,
            "min_via_drill_mm": self.min_via_drill_mm,
            "min_via_diameter_mm": self.min_via_diameter_mm,
            "min_annular_ring_mm": self.min_annular_ring_mm,
            "min_pth_annular_ring_mm": self.min_pth_annular_ring_mm,
            "min_wire_anchor_annular_ring_mm": self.min_wire_anchor_annular_ring_mm,
            "min_hole_diameter_mm": self.min_hole_diameter_mm,
            "max_hole_diameter_mm": self.max_hole_diameter_mm,
            "min_copper_to_edge_mm": self.min_copper_to_edge_mm,
            "min_hole_to_edge_mm": self.min_hole_to_edge_mm,
            "min_hole_to_hole_mm": self.min_hole_to_hole_mm,
            "min_via_hole_to_hole_mm": self.min_via_hole_to_hole_mm,
            "min_pad_hole_to_hole_mm": self.min_pad_hole_to_hole_mm,
            "hole_to_hole_overridden": self.hole_to_hole_overridden,
            "silk_to_hole_danger_mm": self.silk_to_hole_danger_mm,
            "min_silkscreen_width_mm": self.min_silkscreen_width_mm,
            "min_silkscreen_height_mm": self.min_silkscreen_height_mm,
            "min_solder_mask_dam_mm": self.min_solder_mask_dam_mm,
            "min_solder_mask_clearance_mm": self.min_solder_mask_clearance_mm,
            "min_pad_size_mm": self.min_pad_size_mm,
            "min_silk_to_pad_clearance_mm": self.min_silk_to_pad_clearance_mm,
            "silk_to_pad_danger_mm": self.silk_to_pad_danger_mm,
            "silk_to_pad_warning_mm": self.silk_to_pad_warning_mm,
            "silk_exposed_copper_is_error": self.silk_exposed_copper_is_error,
            "silk_minimums_are_error": self.silk_minimums_are_error,
            "silk_under_body_is_error": self.silk_under_body_is_error,
            "min_smd_pad_clearance_mm": self.min_smd_pad_clearance_mm,
            "min_pth_hole_to_track_mm": self.min_pth_hole_to_track_mm,
            "min_inner_pth_hole_to_copper_mm": self.min_inner_pth_hole_to_copper_mm,
            "tht_smd_danger_mm": self.tht_smd_danger_mm,
            "tht_smd_warning_mm": self.tht_smd_warning_mm,
            "min_inner_clearance_mm": self.min_inner_clearance_mm,
            "board_thickness_mm": self.board_thickness_mm,
            "outer_copper_oz": self.outer_copper_oz,
            "inner_copper_oz": self.inner_copper_oz,
            "max_board_width_mm": self.max_board_width_mm,
            "max_board_height_mm": self.max_board_height_mm,
            "via_in_pad_supported": self.via_in_pad_supported,
            "via_in_pad_process_id": self.via_in_pad_process_id,
            "blind_buried_vias_supported": self.blind_buried_vias_supported,
            "micro_vias_supported": self.micro_vias_supported,
            "trace_width_warning_mm": self.trace_width_warning_mm,
            "min_plated_slot_length_width_ratio": self.min_plated_slot_length_width_ratio,
            "trace_width_tolerance": (
                self.trace_width_tolerance.to_dict()
                if self.trace_width_tolerance is not None
                else None
            ),
            "barrel_plating": (
                self.barrel_plating.to_dict() if self.barrel_plating is not None else None
            ),
            "annular_ring_via_warning_mm": self.annular_ring_via_warning_mm,
        }


def hole_to_hole_requirement(rules: DesignRules, pair: str) -> tuple[float, str]:
    """Return the drill edge-to-edge floor (mm) for one hole pair, and its source.

    A pair with no published figure is held to ``min_hole_to_hole_mm``
    (:data:`HOLE_SPACING_FALLBACK`, or :data:`HOLE_SPACING_BOARD_RULE` when a
    board changed the scalar).  For a pair with one, the published figure
    applies unless the scalar is a *stricter board rule*:

    - a scalar above :data:`DEFAULT_HOLE_TO_HOLE_MM`, or an explicit override
      at that value, raises every pair class;
    - a scalar below it (e.g. JLCPCB's 0.45 mm pad-hole override) governs
      unspecified pairs and can still raise the pad-to-pad figure, but never
      tightens via-to-via: it relaxes the margin, it does not add one.

    The result for a specified pair is never below the published figure.

    Args:
        rules: Resolved design rules.  Objects without the pair-specific
            attributes are treated as publishing no pair figure.
        pair: :data:`HOLE_PAIR_VIA`, :data:`HOLE_PAIR_PAD` or
            :data:`HOLE_PAIR_OTHER`.

    Returns:
        ``(required_mm, source)``.
    """
    scalar = rules.min_hole_to_hole_mm
    published: float | None = None
    if pair == HOLE_PAIR_VIA:
        published = getattr(rules, "min_via_hole_to_hole_mm", None)
    elif pair == HOLE_PAIR_PAD:
        published = getattr(rules, "min_pad_hole_to_hole_mm", None)
    overridden = getattr(rules, "hole_to_hole_overridden", False)
    if published is None:
        if overridden or scalar != DEFAULT_HOLE_TO_HOLE_MM:
            return scalar, HOLE_SPACING_BOARD_RULE
        return scalar, HOLE_SPACING_FALLBACK

    if pair == HOLE_PAIR_VIA:
        stricter = scalar > DEFAULT_HOLE_TO_HOLE_MM or (
            overridden and scalar == DEFAULT_HOLE_TO_HOLE_MM
        )
    else:
        stricter = overridden or scalar != DEFAULT_HOLE_TO_HOLE_MM
    if stricter and scalar > published:
        return scalar, HOLE_SPACING_BOARD_RULE
    return published, HOLE_SPACING_CAPABILITY


def conservative_hole_spacing(rules: DesignRules) -> DesignRules:
    """``rules`` with every hole pair held to ``min_hole_to_hole_mm`` (Issue #11983).

    For gates that accept or reject copper a tool has just written (trace
    optimizer, ``fix-drc``, recipe reroutes).  The published pair figures say
    what the fab can drill, so a verdict on an existing board may use them; a
    writer keeps the design margin, which is also the one scalar the generated
    KiCad project enforces.
    """
    return replace(rules, min_via_hole_to_hole_mm=None, min_pad_hole_to_hole_mm=None)


@dataclass
class AssemblyCapabilities:
    """PCBA assembly constraints."""

    # Component constraints
    min_component_pitch_mm: float = 0.4
    min_bga_pitch_mm: float = 0.5
    max_component_height_mm: float = 25.0

    # Supported package types
    supported_packages: list[str] = field(
        default_factory=lambda: [
            "0201",
            "0402",
            "0603",
            "0805",
            "1206",
            "1210",
            "SOT-23",
            "SOT-223",
            "SOT-363",
            "SOIC-8",
            "SOIC-14",
            "SOIC-16",
            "TSSOP-14",
            "TSSOP-16",
            "TSSOP-20",
            "TSSOP-28",
            "QFN",
            "QFP",
            "LQFP",
            "BGA",
        ]
    )

    # Assembly type
    supports_double_sided: bool = True
    supports_bga: bool = True
    supports_fine_pitch: bool = True  # < 0.5mm pitch

    # Service-tier fields (Issue #7204).  A fab that sells several PCBA
    # services with different limits (JLCPCB Economic vs Standard) lists one
    # ``AssemblyCapabilities`` per service in
    # ``ManufacturerProfile.assembly_tiers``; these fields describe what
    # distinguishes a tier.  All default to "no published limit".
    tier_name: str | None = None
    # Smallest chip package the service places, as an imperial size code
    # (e.g. ``"0402"``).  ``None`` = no published minimum.
    min_package: str | None = None
    # Smallest single PCB (width, height) the service accepts unpanelized.
    min_board_size_mm: tuple[float, float] | None = None
    # Whether the service requires edge rails and fiducials.
    requires_rails_and_fiducials: bool = False
    # Minimum build time in working days (``None`` = not published).
    min_build_days: int | None = None

    @property
    def display_name(self) -> str:
        """Human label for messages: the tier name, or a generic label."""
        return self.tier_name or "PCBA"

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization."""
        return {
            "min_component_pitch_mm": self.min_component_pitch_mm,
            "min_bga_pitch_mm": self.min_bga_pitch_mm,
            "max_component_height_mm": self.max_component_height_mm,
            "supported_packages": self.supported_packages,
            "supports_double_sided": self.supports_double_sided,
            "supports_bga": self.supports_bga,
            "supports_fine_pitch": self.supports_fine_pitch,
            "tier_name": self.tier_name,
            "min_package": self.min_package,
            "min_board_size_mm": (list(self.min_board_size_mm) if self.min_board_size_mm else None),
            "requires_rails_and_fiducials": self.requires_rails_and_fiducials,
            "min_build_days": self.min_build_days,
        }


@dataclass
class PartsLibrary:
    """Parts library information for a manufacturer."""

    name: str  # "LCSC", "OPL", etc.
    search_url_template: str  # URL with {part_number} placeholder
    catalog_url: str | None = None

    # Library tiers
    tiers: dict[str, dict] = field(default_factory=dict)
    # e.g., {"basic": {"lead_time_days": 3, "setup_fee": 0},
    #        "extended": {"lead_time_days": 7, "setup_fee": 3}}

    def get_search_url(self, part_number: str) -> str:
        """Get search URL for a part number."""
        return self.search_url_template.format(part_number=part_number)


# Relative window for matching a declared board thickness to a nominal ordering
# thickness: a stackup summed from layer entries (e.g. 1.589 mm) is still a
# nominal 1.6 mm order.
THICKNESS_MATCH_REL_TOL = 0.03


def thickness_close(actual_mm: float, nominal_mm: float) -> bool:
    """True when a declared board thickness is within 3 % of a nominal one."""
    return abs(actual_mm - nominal_mm) <= THICKNESS_MATCH_REL_TOL * nominal_mm


@dataclass(frozen=True)
class CopperOrder:
    """One orderable ``(outer, inner)`` copper build tied to a board thickness.

    ``source_url`` / ``verified_on`` record where and when the fab's capability
    for this build was read (Issue #10983).  Both are ``None`` when the entry
    carries no recorded provenance; a receipt then claims none.
    """

    outer_oz: float
    inner_oz: float
    source_url: str | None = None
    verified_on: str | None = None

    @property
    def option(self) -> tuple[float, float]:
        return (self.outer_oz, self.inner_oz)


# A stackup-derived weight comes from a division (0.0525 mm / 0.035 mm-per-oz
# is 1.4999999999999998), and ``f"{oz:.0f}"`` rounds half to even, so the two
# representations of one 1.5 oz build selected 4layer_1oz and 4layer_2oz.
PRESET_OZ_ROUND_TOLERANCE = 1e-6


def preset_copper_oz(copper_oz: float) -> int:
    """Integer copper weight of the profile preset key for ``copper_oz``.

    Rounds half-up within :data:`PRESET_OZ_ROUND_TOLERANCE`, so every float
    representation of a half-oz weight selects the heavier preset: 1.5 oz is
    ``2`` whether it arrived as ``1.5`` or as ``0.0525 / 0.035``. ``0.5`` is
    ``1``, since profiles carry no ``0oz`` entry (Issue #11138).
    """
    return int(copper_oz + 0.5 + PRESET_OZ_ROUND_TOLERANCE)


@dataclass
class ManufacturerProfile:
    """Complete manufacturer profile with all capabilities."""

    # Basic info
    id: str  # "jlcpcb", "seeed", etc.
    name: str  # "JLCPCB", "Seeed Fusion", etc.
    website: str

    # Design rules keyed by configuration
    # e.g., "2layer_1oz", "4layer_1oz", "4layer_2oz"
    design_rules: dict[str, DesignRules]

    # Assembly capabilities (None if PCB-only).  For a fab with several PCBA
    # service tiers this is the capability *superset* (the most capable tier),
    # so ``supports_assembly()`` and ``kct mfr`` stay truthful.
    assembly: AssemblyCapabilities | None = None

    # PCBA service tiers, cheapest first (Issue #7204).  Empty when the fab
    # publishes a single assembly service: checks then use ``assembly``
    # alone and never invent tiers.
    assembly_tiers: list[AssemblyCapabilities] = field(default_factory=list)

    # Parts library (None if no standard library)
    parts_library: PartsLibrary | None = None

    # Lead times in working days
    lead_times: dict[str, int] = field(
        default_factory=lambda: {
            "pcb_standard": 5,
            "pcb_expedited": 2,
            "pcba_standard": 7,
            "pcba_extended": 20,
        }
    )

    # BOM format for this manufacturer
    bom_format: str = "generic"

    # Supported layer counts
    supported_layers: list[int] = field(default_factory=lambda: [1, 2, 4, 6])

    # Pricing model
    pricing_model: str = "per_pcb"  # "per_pcb", "per_sqin", etc.

    # Export settings: rotation corrections per footprint pattern
    rotation_corrections: dict[str, float] = field(default_factory=dict)

    # Export format IDs (keys into BOM_FORMATTERS / PNP_FORMATTERS registries)
    pnp_format_id: str | None = None

    # Gerber preset ID (key into MANUFACTURER_PRESETS in export/gerber.py)
    gerber_preset_id: str | None = None

    # File naming convention for export outputs
    file_naming: FileNamingConvention = field(default_factory=FileNamingConvention)

    # Whether the fab offers V-scoring at all (Issue #6205).  ``False`` only
    # when the fab's own docs say so (cited in the YAML); ``None`` means
    # unknown, which is never treated as "unsupported".
    supports_vscore: bool | None = None

    # Versioned per-stackup DFM threshold table with per-number provenance
    # (Issue #8839).  ``None`` => this fab has no table (checks unchanged).
    dfm_thresholds: DfmThresholdTable | None = None
    # Orderable options tied to a nominal thickness, separate from measured DFM floors.
    copper_orders_by_size: dict[tuple[int, float], tuple[CopperOrder, ...]] = field(
        default_factory=dict
    )

    def get_dfm_entry(
        self,
        layers: int,
        outer_oz: float,
        inner_oz: float,
        *,
        construction: str | None = None,
    ) -> DfmEntry | None:
        """Strict DFM-table lookup; ``None`` for an uncovered stackup (fail closed).

        ``construction`` (Issue #10925) is a recognised factory construction id
        (``Stackup.jlcpcb_named``, 1.6 mm).  It is tried first and exactly; a
        construction with no entry falls through to the weight snap unchanged,
        so the finished 1.74 oz inner copper of a heavy inner build never snaps
        to 2 oz and an unrecognised stackup stays ``None``.
        """
        if self.dfm_thresholds is None:
            return None
        if construction is not None:
            entry = self.dfm_thresholds.lookup_construction(construction, layers)
            if entry is not None:
                return entry
        return self.dfm_thresholds.lookup(layers, outer_oz, inner_oz)

    def dfm_lookup_weights(
        self,
        layers: int,
        outer_oz: float | None,
        inner_oz: float | None,
        *,
        preset_oz: float,
    ) -> tuple[float, float, bool]:
        """``(outer_oz, inner_oz, assumed)`` to key :meth:`get_dfm_entry` with.

        The one home of the copper-weight defaults for a DFM-table lookup
        (Issue #11814): ``kct check`` and the export receipt both call it, so a
        changed default reaches both.  ``outer_oz`` / ``inner_oz`` are the
        stackup's declared weights, ``None`` where it declares none.
        ``preset_oz`` is the outer weight the caller selects its design-rule
        preset with: it stands in for an undeclared outer weight (1 oz when it
        is zero), and that preset supplies the inner weight a multilayer
        stackup leaves undeclared.  A board of at most two layers has no inner
        copper.  ``assumed`` is true when either weight was defaulted.
        """
        outer = outer_oz if outer_oz is not None else (preset_oz if preset_oz else 1.0)
        assumed = outer_oz is None or (layers > 2 and inner_oz is None)
        if layers <= 2:
            inner = 0.0
        elif inner_oz is not None:
            inner = inner_oz
        else:
            inner = self.get_design_rules(layers, preset_oz).inner_copper_oz
        return outer, inner, assumed

    def design_rules_key(
        self, layers: int = 4, copper_oz: float = 1.0, *, strict: bool = False
    ) -> str:
        """The ``design_rules`` entry ``get_design_rules`` selects for a configuration.

        The single selection path for the profile rules: an exact
        ``<layers>layer_<oz>oz`` entry, else that layer count's 1 oz entry, else
        ``2layer_1oz``, else the first entry. A caller that reports which preset
        stood in for a stack reads the key from here, so it can never name a
        different entry than the one whose floors it applied (Issue #11117).

        The preset is selected by :func:`preset_copper_oz` (half-up), so a
        1.5 oz stack takes the 2 oz preset whichever float represents it
        (Issue #11138). With ``strict=True`` (used by ``kct check`` /
        ``kct readiness``), a heavier-than-1oz outer weight with no profile
        entry raises :class:`UnsupportedCopperWeightError` instead of silently
        falling back to the 1 oz floors (Issue #8836).
        """
        key = f"{layers}layer_{preset_copper_oz(copper_oz)}oz"
        if key in self.design_rules:
            return key

        # Never silently substitute a LIGHTER copper weight's floors for a
        # heavier board (Issue #8836): 2 oz floors are looser-to-tighter than
        # 1 oz, so a 1 oz fallback would pass boards the fab rejects.
        if strict and copper_oz > 1.0 + 1e-6:
            have = sorted({k for k in self.design_rules if k.startswith(f"{layers}layer_")})
            raise UnsupportedCopperWeightError(
                f"{self.name}: no design-rule floors for {layers}-layer boards with "
                f"{copper_oz:g} oz outer copper (profile has: {', '.join(have) or 'none'}). "
                "Add a profile entry with a cited source instead of using 1 oz floors."
            )

        key = f"{layers}layer_1oz"
        if key in self.design_rules:
            return key
        if "2layer_1oz" in self.design_rules:
            return "2layer_1oz"
        return next(iter(self.design_rules))

    def _base_design_rules(
        self, layers: int = 4, copper_oz: float = 1.0, *, strict: bool = False
    ) -> DesignRules:
        """Profile design rules for a configuration, before DFM-table floors."""
        return self.design_rules[self.design_rules_key(layers, copper_oz, strict=strict)]

    def apply_dfm_floors(self, rules: DesignRules, entry: DfmEntry | None) -> DesignRules:
        """Tighten ``rules`` with a DFM-table entry's danger floors (Issue #8857).

        The single merge path: ``kct check``, ``kct mfr apply-rules``,
        ``kct export`` and the generated ``.kicad_dru`` all go through it, so
        they enforce the same floors.  Floors only tighten (``max``).  Outer
        and inner spacing stay separate: ``trace_spacing`` touches only
        ``min_clearance_mm`` (outer) and ``inner_trace_spacing`` only
        ``min_inner_clearance_mm`` (Issue #10925); neither is applied to the
        other's layers.  A threshold the entry does not carry (a construction
        entry's unsourced number) applies nothing, so the profile floor stands.
        The separate trace-width advisory follows the exact entry and clears
        when its threshold is absent; the via annular-ring warning edge
        (:attr:`DesignRules.annular_ring_via_warning_mm`, Issue #11608) is bound
        the same way.
        """
        rules = rules.with_trace_width_advisory(entry).with_annular_ring_via_advisory(entry)
        if entry is None:
            return rules

        t = entry.thresholds
        trace = t.get("trace_spacing")
        updates: dict[str, Any] = {
            "min_clearance_mm": max(
                rules.min_clearance_mm, trace.danger_mm if trace is not None else 0.0
            )
        }
        for name, field_name in (
            ("pad_spacing", "min_smd_pad_clearance_mm"),
            ("annular_ring_via", "min_annular_ring_mm"),
            ("annular_ring_pth", "min_pth_annular_ring_mm"),
            ("mask_bridge", "min_solder_mask_dam_mm"),
        ):
            th = t.get(name)
            if th is not None:
                updates[field_name] = max(getattr(rules, field_name) or 0.0, th.danger_mm)
        tht_smd = t.get("tht_smd_spacing")
        if tht_smd is not None:
            updates["tht_smd_danger_mm"] = max(rules.tht_smd_danger_mm or 0.0, tht_smd.danger_mm)
            if tht_smd.warning_mm is not None:
                updates["tht_smd_warning_mm"] = max(
                    rules.tht_smd_warning_mm or 0.0, tht_smd.warning_mm
                )
        inner = t.get("inner_trace_spacing")
        if inner is not None:
            # ``None`` means the inner layers share the outer floor (#8836).
            base_inner = (
                rules.min_inner_clearance_mm
                if rules.min_inner_clearance_mm is not None
                else updates["min_clearance_mm"]
            )
            if inner.danger_mm > base_inner:
                updates["min_inner_clearance_mm"] = inner.danger_mm
        return replace(rules, **updates)

    def get_design_rules(
        self,
        layers: int = 4,
        copper_oz: float = 1.0,
        *,
        strict: bool = False,
        construction: str | None = None,
        inner_copper_oz: float | None = None,
    ) -> DesignRules:
        """Effective design rules: profile rules tightened by the DFM table.

        With ``strict=True`` (fabs without a table), a heavier-than-1oz outer
        weight with no profile entry raises
        :class:`UnsupportedCopperWeightError` (Issue #8836).  When the fab has
        a ``dfm_thresholds`` entry for the resolved stackup its floors are
        applied here (Issue #8857), so every consumer sees the same numbers.
        ``construction`` (Issue #10925) is a recognised factory construction
        id; its entry is looked up first and exactly, see
        :meth:`get_dfm_entry`.
        For an explicit multilayer stack, pass its inner copper weight to look
        up the measured floors for that construction.
        """
        rules = self._base_design_rules(layers, copper_oz, strict=strict)
        if layers > 2 and inner_copper_oz is not None:
            rules = replace(rules, inner_copper_oz=inner_copper_oz)
        if self.dfm_thresholds is None:
            return rules
        inner = float(rules.inner_copper_oz) if layers > 2 else 0.0
        entry = self.get_dfm_entry(
            layers, float(rules.outer_copper_oz), inner, construction=construction
        )
        effective = self.apply_dfm_floors(rules, entry)
        if copper_oz != rules.outer_copper_oz:
            # A fallback preset keeps its established capability floors. Its
            # measured advisories only apply if the requested weight has evidence.
            requested = self.get_dfm_entry(layers, copper_oz, inner, construction=construction)
            effective = effective.with_trace_width_advisory(requested)
            effective = effective.with_annular_ring_via_advisory(requested)
        return effective

    def copper_options(
        self, layers: int, board_thickness_mm: float | None = None
    ) -> list[tuple[float, float]]:
        """Distinct ``(outer_oz, inner_oz)`` builds the profile offers for a layer count.

        Derived from the ``<N>layer_*`` design-rule entries so the stackup-vs-order
        preflight check (issue #7209) compares against what the fab provides.
        A nominal thickness also selects any verified thickness-specific orders.
        """
        prefix = f"{layers}layer_"
        options: list[tuple[float, float]] = []
        for key, rules in self.design_rules.items():
            if key.startswith(prefix):
                opt = (float(rules.outer_copper_oz), float(rules.inner_copper_oz))
                if opt not in options:
                    options.append(opt)
        if board_thickness_mm is not None:
            for (n_layers, nominal), orders in self.copper_orders_by_size.items():
                if n_layers != layers or not thickness_close(board_thickness_mm, nominal):
                    continue
                for order in orders:
                    if order.option not in options:
                        options.append(order.option)
        return options

    def copper_order_thicknesses(self, layers: int, option: tuple[float, float]) -> list[float]:
        """Nominal board thicknesses (mm) at which a thickness-keyed order is offered.

        Empty when ``option`` is not in ``copper_orders_by_size`` for ``layers``
        (e.g. it comes from ``design_rules`` and applies at every thickness).
        """
        return sorted(
            nominal
            for (n_layers, nominal), orders in self.copper_orders_by_size.items()
            if n_layers == layers and any(order.option == option for order in orders)
        )

    def copper_order_entry(
        self, layers: int, option: tuple[float, float], board_thickness_mm: float | None
    ) -> CopperOrder | None:
        """The thickness-keyed order offering ``option`` at this board thickness.

        ``design_rules`` builds apply at every thickness and record no
        provenance, so a build only they offer returns ``None`` (Issue #10983).
        """
        if board_thickness_mm is None:
            return None
        for (n_layers, nominal), orders in self.copper_orders_by_size.items():
            if n_layers != layers or not thickness_close(board_thickness_mm, nominal):
                continue
            for order in orders:
                if order.option == option:
                    return order
        return None

    def get_part_search_url(self, part_number: str) -> str | None:
        """Get URL to search for a part in manufacturer's library."""
        if self.parts_library:
            return self.parts_library.get_search_url(part_number)
        return None

    def supports_assembly(self) -> bool:
        """Check if manufacturer offers PCBA services."""
        return self.assembly is not None

    def get_assembly_tiers(self) -> list[AssemblyCapabilities]:
        """PCBA service tiers, cheapest first.

        Returns ``assembly_tiers`` when the fab publishes several services,
        else ``[assembly]`` for a single-service fab, else ``[]`` (PCB-only).
        """
        if self.assembly_tiers:
            return list(self.assembly_tiers)
        if self.assembly is not None:
            return [self.assembly]
        return []

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization."""
        return {
            "id": self.id,
            "name": self.name,
            "website": self.website,
            "supported_layers": self.supported_layers,
            "bom_format": self.bom_format,
            "pricing_model": self.pricing_model,
            "lead_times": self.lead_times,
            "supports_assembly": self.supports_assembly(),
            "has_parts_library": self.parts_library is not None,
        }
