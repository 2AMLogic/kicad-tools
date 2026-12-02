"""
Pydantic models for .kct project specification format.

Defines the schema for PCB project specifications including:
- Project metadata
- Design intent and interfaces
- Requirements (electrical, mechanical, environmental)
- Suggestions and preferences
- Design decisions with rationale
- Progress tracking and validation results
"""

from __future__ import annotations

import datetime
import math
import re
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal

try:
    from pydantic import (
        BaseModel,
        ConfigDict,
        Field,
        ValidationInfo,
        field_validator,
        model_validator,
    )
except ImportError as e:
    raise ImportError(
        "pydantic is required for the spec module. "
        "Install it with: pip install 'kicad-tools[mcp]' or pip install pydantic"
    ) from e


__all__ = [
    "SpecModel",
    "ProjectSpec",
    "ProjectMetadata",
    "ProjectVariant",
    "ProjectArtifacts",
    "BuildConfig",
    "DesignIntent",
    "Interface",
    "Requirements",
    "ElectricalRequirements",
    "InputRequirements",
    "OutputRail",
    "MechanicalRequirements",
    "MountingHole",
    "MountingHoleGroupSpec",
    "KeepOut",
    "EnvironmentalRequirements",
    "ManufacturingRequirements",
    "EscalationPolicy",
    "Compliance",
    "Suggestions",
    "ComponentSuggestion",
    "BOMEntry",
    "PurchasingEntry",
    "TerminalAssignment",
    "ChassisEndpoint",
    "HarnessNode",
    "HarnessEndpoint",
    "HarnessWire",
    "SeriesPath",
    "HarnessSpec",
    "LeadFormProfile",
    "LeadProfile",
    "WireTermination",
    "NoLeadPad",
    "FirmwarePin",
    "FirmwareTarget",
    "FirmwareDeclarations",
    "SmdLandPattern",
    "SmdPadTarget",
    "SmdPasteAperture",
    "SmdCompoundPadTarget",
    "SmdLandOutline",
    "SmdLandRectangle",
    "SmdStencilWindow",
    "MountingHoleDeclaration",
    "DimensionLimits",
    "FinishedHoleGuarantee",
    "FinishedBoardThicknessTolerance",
    "PinInPastePad",
    "Decision",
    "Progress",
    "PhaseProgress",
    "Validation",
    "ValidationResult",
    "DesignPhase",
    "PhaseStatus",
]


class SpecModel(BaseModel):
    """Base model for every ``.kct`` schema node.

    ``extra="allow"`` is a deliberate, load-bearing choice, not a convenience.

    A ``.kct`` file is a *human-authored configuration file that kicad-tools
    rewrites in place* (``kct spec decide``, ``kct spec check``, and any caller
    of :func:`kicad_tools.spec.parser.save_spec`). Pydantic's default
    ``extra="ignore"`` is the right policy for parsing a throwaway API payload
    and exactly the wrong policy for a round-tripped config file: every key the
    schema does not define would be dropped from the model at load time and
    therefore **silently deleted from the user's file on the next write**.

    Keeping unknown keys on the model means ``model_dump()`` round-trips them,
    so a writer can never destroy content it does not understand. The obvious
    cost of ``extra="allow"`` -- that it also swallows genuine typos -- is paid
    down by :func:`kicad_tools.spec.parser.collect_unknown_keys`, which
    ``kct spec validate`` reports as warnings so schema drift stays *visible*
    instead of becoming *destructive*.
    """

    model_config = ConfigDict(extra="allow")


class DesignPhase(str, Enum):
    """Design phase enumeration."""

    CONCEPT = "concept"
    ARCHITECTURE = "architecture"
    SCHEMATIC = "schematic"
    LAYOUT = "layout"
    REVIEW = "review"
    PRODUCTION = "production"


class PhaseStatus(str, Enum):
    """Phase status enumeration."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class ProjectArtifacts(SpecModel):
    """Project file artifacts."""

    schematic: str | None = Field(default=None, description="Path to schematic file")
    pcb: str | None = Field(default=None, description="Path to PCB file (unrouted)")
    pcb_routed: str | None = Field(
        default=None,
        description=(
            "Path to routed PCB file. If unset, defaults to '<pcb_stem>_routed.kicad_pcb' "
            "alongside the PCB. Consumed by `kct build` (see _run_step_route)."
        ),
    )
    project: str | None = Field(default=None, description="Path to KiCad project file")


class BuildConfig(SpecModel):
    """Build-pipeline configuration (`kct build`).

    Currently carries the route-step discovery contract. Boards whose
    routing entry point is a recipe script invocation (rather than a
    standalone ``route_demo.py`` / ``route.py``) declare it here so the
    build pipeline invokes the *same* command their CI gates use — with
    all the diff-pair / match-group / seed / layer flags baked into the
    recipe — instead of falling through to the generic ``kct route``
    autorouter, which drops those flags.
    """

    route_recipe: str | None = Field(
        default=None,
        description=(
            "Command that routes the committed unrouted PCB into "
            "``*_routed.kicad_pcb``. Interpreted relative to the project "
            "directory and run with the project's Python interpreter, e.g. "
            "``generate_design.py --step route``. When set, `kct build`'s "
            "route step invokes it verbatim (forwarding the output dir as a "
            "positional argument) instead of probing for route_demo.py / "
            "route.py or falling back to generic `kct route`. See "
            "``_run_step_route`` for the full probe order."
        ),
    )


class ProjectVariant(SpecModel):
    """Designate an assembly independently of its design phase or release status."""

    role: Literal["working", "comparison", "archived"]
    label: str | None = Field(default=None, description="Display name for this assembly")

    def designation(self) -> dict[str, str]:
        """Fields shared by the status display and the portable manufacturing record."""
        return self.model_dump(include={"role", "label"}, exclude_none=True)


class ProjectMetadata(SpecModel):
    """Project metadata and identification."""

    name: str = Field(..., description="Project name")
    revision: str = Field(default="A", description="Project revision")
    created: datetime.date | None = Field(default=None, description="Creation date")
    author: str | None = Field(default=None, description="Author name or email")
    description: str | None = Field(default=None, description="Brief project description")
    artifacts: ProjectArtifacts | None = Field(default=None, description="Project file paths")
    variant: ProjectVariant | None = Field(default=None, description="Assembly designation")

    def assembly_variant_record(self) -> dict[str, str] | None:
        """Identify the assembly after its bundle leaves the project directory."""
        if self.variant is None:
            return None
        return {"name": self.name, "revision": self.revision, **self.variant.designation()}


class Interface(SpecModel):
    """Interface definition for the design."""

    name: str = Field(..., description="Interface name")
    type: str = Field(..., description="Interface type (e.g., usb_c_pd_sink, power_rail, gpio)")
    description: str | None = Field(default=None, description="Interface description")
    # Type-specific fields stored flexibly
    profiles: list[str] | None = Field(default=None, description="Supported profiles for USB PD")
    voltage: str | None = Field(default=None, description="Voltage for power rails")
    current_max: str | None = Field(default=None, description="Maximum current")
    pins: list[str] | None = Field(default=None, description="Pin assignments")
    protocol: str | None = Field(default=None, description="Communication protocol")
    # Off-board assembly fields (issue #3531b): subsystems that connect
    # through a board connector but are not placed on the PCB (e.g.
    # supercap banks wired through terminal blocks).  Reports use these
    # to document where the parts went and to add hand-solder BOM rows.
    off_board: bool = Field(
        default=False,
        description="True when the assembly is not placed on the PCB",
    )
    connector: str | None = Field(
        default=None,
        description="Board connector reference the assembly wires to (e.g. 'J3')",
    )
    part: str | None = Field(
        default=None, description="Part number for the off-board assembly cells"
    )
    qty: int | None = Field(default=None, description="Quantity of cells/parts in the assembly")
    capacitance: str | None = Field(
        default=None, description="Capacitance for energy-storage interfaces"
    )
    assembly: str | None = Field(
        default=None,
        description=(
            "Assembly method (e.g. 'hand_solder'); off-board parts are DNP for fab assembly"
        ),
    )
    wiring: str | None = Field(
        default=None,
        description="Human-readable wiring description (connector pin -> assembly terminal)",
    )


class DesignIntent(SpecModel):
    """High-level design intent - the 'why' before the 'what'."""

    summary: str = Field(..., description="Brief summary of what the board does")
    use_cases: list[str] | None = Field(default=None, description="Intended use cases")
    interfaces: list[Interface] | None = Field(default=None, description="External interfaces")
    constraints: list[str] | None = Field(
        default=None, description="Key constraints driving the design"
    )


class InputRequirements(SpecModel):
    """Input power/signal requirements."""

    voltage: dict[str, str] | None = Field(
        default=None, description="Voltage range (min, max, nominal)"
    )
    current: dict[str, str] | None = Field(
        default=None, description="Current limits (max, typical)"
    )
    frequency: dict[str, str] | None = Field(
        default=None, description="Frequency range for signals"
    )


class OutputRail(SpecModel):
    """Output power rail specification."""

    rail: str = Field(..., description="Rail name or voltage")
    tolerance: str | None = Field(default=None, description="Voltage tolerance (e.g., ±2%)")
    current_max: str | None = Field(default=None, description="Maximum current")
    ripple_max: str | None = Field(default=None, description="Maximum ripple voltage")
    efficiency_min: str | None = Field(default=None, description="Minimum efficiency")
    load_regulation: str | None = Field(default=None, description="Load regulation spec")


class ElectricalRequirements(SpecModel):
    """Electrical requirements and specifications."""

    input: InputRequirements | None = Field(default=None, description="Input requirements")
    outputs: list[OutputRail] | None = Field(default=None, description="Output rail specifications")
    signals: dict[str, Any] | None = Field(
        default=None, description="Signal specifications (impedance, timing, etc.)"
    )
    esd_protection: str | None = Field(default=None, description="ESD protection level")
    isolation: str | None = Field(default=None, description="Isolation requirements")


class MountingHole(SpecModel):
    """Mounting hole specification."""

    x: str = Field(..., description="X position")
    y: str = Field(..., description="Y position")
    diameter: str = Field(..., description="Hole diameter")
    plated: bool = Field(default=False, description="Whether hole is plated")


class KeepOut(SpecModel):
    """Keep-out region specification."""

    region: dict[str, str] = Field(..., description="Region bounds (x, y, width, height)")
    reason: str = Field(..., description="Reason for keep-out")
    layers: list[str] | None = Field(default=None, description="Affected layers")


class MountingHoleGroupSpec(SpecModel):
    """Placeable group of mounting holes with fixed relative geometry.

    Issue #3352 (Q3 reframe): mounting holes form a rigid pattern that can be
    *placed* as a unit when auto-pcb-size escalation grows the board.  The
    group's anchor moves; the holes within it preserve their relative
    positions.  This replaces the older "refuse if any mounting hole present"
    behaviour with a richer primitive: layouts can grow as long as the hole
    group still fits within the escalated envelope at its declared anchor.

    The geometry conventions are:
      - ``holes`` are ``(x, y)`` positions in millimetres *relative to the
        group's local origin* (NOT board coordinates).
      - ``anchor`` is the position in *board coordinates* where the group's
        local origin sits.  The on-board hole position is therefore
        ``(anchor_x + hole_x, anchor_y + hole_y)``.
      - ``hole_diameter_mm`` applies uniformly to all holes in the group
        (M3 = 3.2 mm clearance is the default; matches softstart rev B).
      - ``keepout_radius_mm`` is the no-copper radius around each hole that
        the router treats as a soft obstacle.

    Consumed by the :class:`kicad_tools.pcb.mounting_holes.MountingHoleGroup`
    primitive, which handles the geometric placement / envelope-fit check.

    Attributes:
        holes: List of ``(x, y)`` hole positions in mm, relative to anchor.
        anchor: Default placement position ``(x, y)`` in mm, in board coords.
        hole_diameter_mm: Clearance hole diameter in mm (default 3.2 = M3).
        keepout_radius_mm: No-copper keepout radius in mm (default 5.0).
    """

    holes: list[tuple[float, float]] = Field(
        ...,
        description=(
            "List of (x, y) hole positions in mm, relative to the group's "
            "local origin.  Must contain at least one hole."
        ),
    )
    anchor: tuple[float, float] = Field(
        ...,
        description=(
            "Default placement position (x, y) in mm, in board coordinates. "
            "The auto-pcb-size escalation loop may move this anchor when "
            "the board envelope changes."
        ),
    )
    hole_diameter_mm: float = Field(
        default=3.2,
        description="Clearance hole diameter in mm (default 3.2 mm = M3 clearance).",
    )
    keepout_radius_mm: float = Field(
        default=5.0,
        description=(
            "No-copper keepout radius in mm around each hole.  Treated as a "
            "soft obstacle by the auto-router."
        ),
    )

    @field_validator("holes")
    @classmethod
    def validate_holes_nonempty(cls, v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        """Reject empty hole lists -- a group with zero holes is meaningless."""
        if not v:
            raise ValueError(
                "MountingHoleGroupSpec.holes must contain at least one hole; "
                "omit the field entirely if no mounting holes are required."
            )
        return v

    @field_validator("hole_diameter_mm", "keepout_radius_mm")
    @classmethod
    def validate_positive_dimensions(cls, v: float) -> float:
        """Hole diameter and keepout radius must be positive."""
        if v <= 0:
            raise ValueError(f"Dimension must be positive, got {v}")
        return v


class MechanicalRequirements(SpecModel):
    """Mechanical requirements and form factor."""

    dimensions: dict[str, str] | None = Field(
        default=None, description="Board dimensions (width, height, thickness)"
    )
    mounting_holes: list[MountingHole] | None = Field(
        default=None, description="Mounting hole positions"
    )
    mounting_hole_group: MountingHoleGroupSpec | None = Field(
        default=None,
        description=(
            "Issue #3352: Placeable mounting hole group with fixed relative "
            "geometry.  Preferred over the flat ``mounting_holes`` list when "
            "auto-pcb-size escalation is enabled; the group can be repositioned "
            "as a unit when the board envelope grows, while preserving the hole "
            "pattern.  When both fields are present, ``mounting_hole_group`` "
            "takes precedence for routing/escalation; ``mounting_holes`` is "
            "retained for backwards compatibility with non-grouped layouts."
        ),
    )
    keep_outs: list[KeepOut] | None = Field(default=None, description="Keep-out regions")
    edge_clearance: str | None = Field(
        default=None, description="Required clearance from board edge"
    )
    weight_max: str | None = Field(default=None, description="Maximum board weight")
    enclosure: str | None = Field(default=None, description="Target enclosure reference")
    envelope_hard: bool = Field(
        default=False,
        description=(
            "Issue #3352: When True, ``dimensions`` is a non-negotiable "
            "enclosure constraint and auto-pcb-size escalation refuses to "
            "grow the board, emitting an actionable error suggesting layer / "
            "clearance / BOM levers instead.  Default False -- dimensions "
            "are treated as initial sizing only and may be grown by "
            "escalation when routability requires it."
        ),
    )


class TemperatureRange(SpecModel):
    """Temperature range specification."""

    operating: list[str] | None = Field(default=None, description="Operating range [min, max]")
    storage: list[str] | None = Field(default=None, description="Storage range [min, max]")


class EnvironmentalRequirements(SpecModel):
    """Environmental requirements."""

    temperature: TemperatureRange | None = Field(default=None, description="Temperature ranges")
    humidity: str | None = Field(default=None, description="Humidity rating")
    vibration: str | None = Field(default=None, description="Vibration resistance")
    ip_rating: str | None = Field(default=None, description="IP rating")


_COPPER_WEIGHT_RE = re.compile(r"^\s*([\d.]+)\s*(?:oz)?\s*$", re.IGNORECASE)


def _parse_copper_weight_oz(value: int | float | str) -> float:
    """Parse a copper weight value to float oz.

    Accepts:
      - int or float (returned as-is, e.g. 2 -> 2.0)
      - str like '2oz', '0.5oz', '2 oz', '2OZ', or bare '2'

    Raises ValueError for unrecognised formats.
    """
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid copper_weight type: {type(value).__name__}. "
            "Expected a number or string like '2oz', '0.5oz', '1 oz'."
        )
    m = _COPPER_WEIGHT_RE.match(value)
    if m is None:
        raise ValueError(
            f"Invalid copper_weight: '{value}'. "
            "Expected a number or string like '2oz', '0.5oz', '1 oz'."
        )
    return float(m.group(1))


class EscalationPolicy(SpecModel):
    """Issue #3352: Routing escalation policy for the auto-* ladder.

    Declares the order in which the routing system will attempt to overcome
    over-constrained designs.  Each rung in the ladder corresponds to a
    different *axis* of slack (more layers, larger envelope, etc.) and the
    routing system will only escalate along axes the recipe permits.

    The ``ladder`` field selects between five composable strategies:

    - ``"layers-first"`` (default): exhaust the layer escalation ladder
      (2L -> 4L -> 6L) at the current envelope before trying size escalation.
      Cheapest at JLCPCB prototype quantities (qty 5) where layer adds are
      cheaper than envelope upgrades.
    - ``"size-first"``: walk the manufacturer's size-tier ladder before
      adding layers.  Preferred when the board's mechanical envelope is
      genuinely negotiable and the user values 2-layer cost optimization
      at production volume.
    - ``"layers-only"``: layer escalation only; refuse to grow the envelope.
      Equivalent to ``layers-first`` + ``envelope_hard=True`` but declared
      on the manufacturing side rather than the mechanical side.
    - ``"size-only"``: size escalation only; refuse to add layers.
      Useful when layer count is fixed by cost or stackup constraints.
    - ``"none"``: no escalation; refuse to escalate either axis.  The
      routing system reports the best-attempt result and lets the recipe
      author decide how to respond.

    The policy composes with :attr:`MechanicalRequirements.envelope_hard`:
    when the recipe declares the envelope as a hard mechanical constraint,
    any ``ladder`` value containing ``"size"`` falls back to layer-only
    behaviour (the size axis is implicitly disabled).

    The ``max_layers`` ceiling caps the layer escalation ladder.  The
    ``max_size_tier`` ceiling caps the size-tier escalation ladder by
    index into the manufacturer's :data:`MFR_SIZE_TIER_LADDERS` entry.
    A ``None`` ceiling means "use the manufacturer's maximum tier".

    The ``density_threshold_viols_per_cm2`` field is the DRC density
    trigger used by the size-escalation logic to discriminate "true
    envelope over-constraint" from "single hot-spot we can hand-fix".
    Hardcoded for now per Issue #3352 Q4 decision -- promote to a CLI
    flag if empirical evidence shows recipe-by-recipe tuning is needed.

    The ``starting_layers`` field is the lower rung of the layer
    escalation ladder.  Default 2 preserves the historical behaviour
    (probe 2L first, then 4L, then 6L).  Boards that have no realistic
    chance of routing at 2L can opt out of the 2L tax by declaring
    ``starting_layers=4`` (ladder becomes ``[4, 6]``).  Per Issue #3400,
    the field is bounded ``[2, 6]`` and must be ``<= max_layers``.

    Attributes:
        ladder: Escalation strategy selector.
        max_layers: Layer escalation ceiling (default 4 -- covers 2L, 4L).
        starting_layers: Layer escalation floor (default 2 -- start at 2L).
            Set to 4 to skip the 2L probe entirely (Issue #3400).
        max_size_tier: Size-tier ceiling (index into MFR_SIZE_TIER_LADDERS
            for the manufacturer; None = use manufacturer's max).
        density_threshold_viols_per_cm2: DRC violation density that
            triggers escalation (per Issue #3352 Q4: 0.5 viols/cm^2).
    """

    ladder: Literal[
        "layers-first",
        "size-first",
        "layers-only",
        "size-only",
        "none",
    ] = Field(
        default="layers-first",
        description=(
            "Escalation strategy.  See class docstring for the five options "
            "and their cost/policy implications."
        ),
    )
    max_layers: int = Field(
        default=4,
        description=(
            "Maximum layer count the escalation ladder may reach.  Default 4 "
            "covers the common 2L -> 4L transition; recipes that need 6L+ "
            "must opt in explicitly."
        ),
    )
    starting_layers: int = Field(
        default=2,
        ge=2,
        le=6,
        description=(
            "Lower rung of the layer escalation ladder (Issue #3400).  "
            "Default 2 preserves the historical 2L->4L->6L ladder.  Boards "
            "with no realistic chance of routing at 2L can opt out of the "
            "2L tax by declaring ``starting_layers=4`` (ladder becomes "
            "``[4, 6]``).  Must be <= max_layers."
        ),
    )
    max_size_tier: int | None = Field(
        default=None,
        description=(
            "Index into the manufacturer's size-tier ladder (see "
            ":data:`kicad_tools.router.mfr_limits.MFR_SIZE_TIER_LADDERS`) "
            "above which size escalation refuses.  ``None`` (default) means "
            "use the manufacturer's largest available tier."
        ),
    )
    density_threshold_viols_per_cm2: float = Field(
        default=0.5,
        description=(
            "DRC violation density (per cm^2 of board area) that triggers "
            "auto-pcb-size escalation.  Per Issue #3352 Q4: hardcoded at "
            "0.5 viols/cm^2 based on the softstart rev B 132/150 = 0.88 "
            "case.  Tunable here for forward compatibility; promote to a "
            "CLI flag if recipe-by-recipe tuning becomes necessary."
        ),
    )
    packing_overhead: float = Field(
        default=2.5,
        description=(
            "Issue #3403: heuristic packing-density multiplier used by "
            "the pre-route sum-of-clearances area estimator.  The estimator "
            "computes ``packing_overhead * (sum(footprint_area + "
            "clearance_perimeter) + routing_channel_estimate)`` -- the "
            "multiplier accounts for the geometric inefficiency of routing "
            "channels, vias, fillets, and component keepouts not modeled "
            "by the per-footprint terms.  Default 2.5 is a moderate "
            "prototype-density figure; bump to 3.0+ for tightly packed "
            "designs or down to 1.8 for very loose layouts.  Set to 0 to "
            "disable the pre-route check (reactive DRC-density backstop "
            "still applies).  Tunable per recipe via spec or per invocation "
            "via the ``--packing-overhead`` CLI flag."
        ),
    )

    @field_validator("max_layers")
    @classmethod
    def validate_max_layers(cls, v: int) -> int:
        """Layer count must be a positive even number (KiCad convention)."""
        if v < 1:
            raise ValueError(f"max_layers must be >= 1, got {v}")
        return v

    @field_validator("max_size_tier")
    @classmethod
    def validate_max_size_tier(cls, v: int | None) -> int | None:
        """Size-tier index must be non-negative when present."""
        if v is not None and v < 0:
            raise ValueError(f"max_size_tier must be >= 0, got {v}")
        return v

    @field_validator("density_threshold_viols_per_cm2")
    @classmethod
    def validate_density_threshold(cls, v: float) -> float:
        """Density threshold must be positive (negative makes no physical sense)."""
        if v <= 0:
            raise ValueError(f"density_threshold_viols_per_cm2 must be positive, got {v}")
        return v

    @field_validator("packing_overhead")
    @classmethod
    def validate_packing_overhead(cls, v: float) -> float:
        """Packing overhead must be non-negative (0 disables the pre-route check)."""
        if v < 0:
            raise ValueError(f"packing_overhead must be >= 0, got {v}")
        return v

    @model_validator(mode="after")
    def validate_starting_layers_le_max(self) -> EscalationPolicy:
        """Issue #3400: starting_layers must not exceed max_layers."""
        if self.starting_layers > self.max_layers:
            raise ValueError(
                f"starting_layers ({self.starting_layers}) must be <= "
                f"max_layers ({self.max_layers}); a ladder cannot start "
                f"above its ceiling."
            )
        return self


class DimensionLimits(SpecModel):
    """Inclusive lower and upper limit of one linear drawing dimension, in millimetres."""

    min_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Smallest allowed value, in millimetres (inclusive).",
    )
    max_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Largest allowed value, in millimetres (inclusive).",
    )

    @model_validator(mode="after")
    def _validate_order(self) -> DimensionLimits:
        if self.min_mm > self.max_mm:
            raise ValueError("limits require min_mm <= max_mm")
        return self


class FinishedHoleGuarantee(SpecModel):
    """A finished-hole interval the fabricator documented for selected holes (Issue #10476).

    An order-specific guarantee: the fabricator confirmed that the holes of
    *refs* will finish between :attr:`min_mm` and :attr:`max_mm`, inclusive.
    Assembly preflight uses it instead of the general order tolerance for
    those holes, and only for the spec's target fab; :attr:`source` must
    name the order note, email or quote that documents it.
    """

    refs: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "Reference designators or dash-separated ranges (e.g. 'C1' or "
            "'C1-C4') whose mounting holes the guarantee covers."
        ),
    )
    min_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Guaranteed smallest finished-hole diameter, in millimetres (inclusive).",
    )
    max_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Guaranteed largest finished-hole diameter, in millimetres (inclusive).",
    )
    source: str = Field(
        ...,
        description=(
            "Where the fabricator documented it: an order note, email or quote reference."
        ),
    )

    @field_validator("refs", mode="before")
    @classmethod
    def _wrap_single_ref(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [value]
        return value

    @field_validator("refs")
    @classmethod
    def _validate_refs(cls, refs: list[str]) -> list[str]:
        if any(not ref.strip() for ref in refs):
            raise ValueError("finished-hole guarantee requires non-empty refs")
        return refs

    @field_validator("source")
    @classmethod
    def _validate_source(cls, source: str) -> str:
        if not source.strip():
            raise ValueError(
                "finished-hole guarantee requires a source (order note, email or quote reference)"
            )
        return source

    @model_validator(mode="after")
    def _validate_interval(self) -> FinishedHoleGuarantee:
        if self.min_mm > self.max_mm:
            raise ValueError("limits require min_mm <= max_mm")
        return self


class FinishedSlotTolerance(SpecModel):
    """Lower deviation of both finished dimensions of a plated routed slot."""

    lower_mm: float = Field(le=0, strict=True, allow_inf_nan=False)
    source: str = Field(pattern=r"\S", description="Fabricator specification or order guarantee.")


class FinishedBoardThicknessTolerance(SpecModel):
    """Upper deviation of the finished PCB thickness for this order (Issue #11491)."""

    upper_mm: float = Field(ge=0, strict=True, allow_inf_nan=False)
    source: str = Field(pattern=r"\S", description="Fabricator specification or order guarantee.")


class HolePositionTolerance(SpecModel):
    """Source and interpretation of the position limit for each finished PTH centre."""

    geometry: Literal["per_axis", "radial"]
    maximum_mm: float = Field(ge=0, strict=True, allow_inf_nan=False)
    source: str = Field(
        pattern=r"\S", description="Fabricator drawing or published position limit."
    )


class PinInPastePad(SpecModel):
    """A plated through-hole pad ordered for pin-in-paste reflow (Issue #11275).

    The assembler fills the hole with the paste of the stencil window it sits
    in and solders the lead during reflow, so the overlap the footprint's own
    hole shares with that window is intended. ``kct export --via-land-overlap``
    reports such an overlap as ``pin_in_paste`` instead of ``undeclared``. The
    designer names the drilled pad by its exact KiCad reference and non-empty
    pad number, plus a ``source`` recording where the pin-in-paste intent is
    documented. A pad name or number alone is never a declaration. The
    declaration records intent only: no hole size, paste volume or
    manufacturer limit is checked against it.
    """

    ref: str = Field(
        ...,
        description="Exact KiCad reference designator of the drilled footprint (e.g. 'J1').",
    )
    pad: str = Field(
        ..., description="Exact KiCad pad number of the drilled pad (e.g. '1' or 'A1')"
    )
    source: str = Field(
        ...,
        description=(
            "Where the pin-in-paste intent is documented (e.g. assembly drawing "
            "note, order remark)."
        ),
    )

    @field_validator("ref")
    @classmethod
    def validate_reference(cls, ref: str) -> str:
        if not ref.strip():
            raise ValueError("a pin-in-paste pad declaration requires a reference designator")
        return ref.strip()

    @field_validator("pad", mode="before")
    @classmethod
    def normalize_pad(cls, value: Any) -> Any:
        """Accept the pad number as a string or integer, like ``WireTermination.pad``."""
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                "a pin-in-paste pad declaration requires a pad number (string or integer)"
            )
        return value.strip()

    @field_validator("source")
    @classmethod
    def validate_source(cls, source: str) -> str:
        if not source.strip():
            raise ValueError(
                "a pin-in-paste pad declaration requires a non-empty source "
                "(assembly drawing note, order remark or design record)"
            )
        return source


class ManufacturingRequirements(SpecModel):
    """Manufacturing requirements and constraints."""

    hole_position_tolerance: HolePositionTolerance | None = Field(
        default=None,
        description="Optional independent per-hole position bound for modeling straight-lead pair fit.",
    )
    finished_slot_tolerance: FinishedSlotTolerance | None = Field(
        default=None, description="Finished plated-slot tolerance on both axes for this order."
    )
    finished_thickness_tolerance: FinishedBoardThicknessTolerance | None = Field(
        default=None,
        description="Upper finished PCB thickness tolerance for this order (Issue #11491).",
    )
    order_thickness_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Nominal finished PCB thickness selected for purchase, in millimetres.",
    )
    layers: dict[str, int] | None = Field(
        default=None, description="Layer count (preferred, min, max)"
    )
    stackup: list[str] | None = Field(
        default=None,
        description=(
            "Optional human-readable description of each PCB layer "
            "(e.g., ['F.Cu (signal)', 'In1.Cu (GND plane)', ...]). "
            "Captured for documentation/audit; not consumed by the router."
        ),
    )
    copper_weight: float | None = Field(
        default=None,
        description="Copper weight in oz/ft^2 (e.g., 1, 2, '2oz', '0.5oz')",
    )
    min_trace: str | None = Field(default=None, description="Minimum trace width")
    min_space: str | None = Field(default=None, description="Minimum spacing")
    min_via: str | None = Field(default=None, description="Minimum via size")
    min_drill: str | None = Field(default=None, description="Minimum drill size")
    target_fab: str | None = Field(default=None, description="Target fabricator (e.g., jlcpcb)")
    assembly: str | None = Field(
        default=None, description="Assembly type (smt, through_hole, both)"
    )
    finish: str | None = Field(default=None, description="Surface finish (HASL, ENIG, etc.)")
    solder_mask: str | None = Field(default=None, description="Solder mask color")
    silkscreen: str | None = Field(default=None, description="Silkscreen color")
    silkscreen_min_reference_height_mm: float | None = Field(
        default=None,
        description=(
            "Issue #9448: declared minimum character height (mm) for reference "
            "designators only.  Unset (the default) holds designators to the "
            "target fab's silkscreen text-height floor like every other silk "
            "text.  When set below that floor it relaxes the designator floor "
            "in the generated .kicad_dru and in `kct check`; labels and board "
            "text keep the fab floor.  Must be >= 0.8 mm.  The declaration is "
            "reported by `kct readiness` as an accepted deviation."
        ),
    )
    escalation: EscalationPolicy | None = Field(
        default=None,
        description=(
            "Issue #3352: Auto-routing escalation policy.  When unset (the "
            "default), no auto-escalation is performed -- the router uses "
            "the declared layer count / envelope and reports the best "
            "attempt.  When set, the router walks the declared ladder "
            "before reporting refusal."
        ),
    )
    finished_hole_tolerance_mm: float | None = Field(
        default=None,
        le=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Issue #10299: the fabricator's applicable *lower* "
            "finished-hole tolerance, in millimetres -- the most the "
            "finished (plated) hole may fall below the nominal drill.  "
            "Sign convention: zero or negative; a positive value is "
            "rejected because it would claim the hole only grows.  "
            "Worked example: -0.08 means a 2.20 mm nominal hole may "
            "finish at 2.12 mm minimum, so a lead needing 2.10 mm "
            "still clears by +0.02 mm at worst.  Assembly preflight "
            "uses it for the tolerance-adjusted lead-fit margin.  "
            "Requires ``finished_hole_tolerance_source``."
        ),
    )
    finished_hole_tolerance_source: str | None = Field(
        default=None,
        validate_default=True,
        description=(
            "Issue #10299: where the finished-hole tolerance was published "
            "(e.g. 'JLCPCB capabilities, through-hole tolerances').  "
            "Required when ``finished_hole_tolerance_mm`` or "
            "``finished_hole_tolerance_upper_mm`` is set."
        ),
    )
    finished_hole_tolerance_upper_mm: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Issue #10476: the fabricator's applicable *upper* "
            "finished-hole tolerance, in millimetres -- the most the "
            "finished (plated) hole may exceed the nominal drill.  "
            "Sign convention: zero or positive; a negative value is "
            "rejected because it would claim the hole only shrinks.  "
            "Worked example: 0.13 means a 2.00 mm nominal hole may "
            "finish at 2.13 mm maximum, so a mounting drawing's 2.10 mm "
            "limit is overrun by 0.03 mm.  Assembly preflight compares "
            "each evidenced end of the finished-hole interval with a "
            "declared mounting drawing; a missing bound leaves that "
            "side unassessed.  Requires ``finished_hole_tolerance_source``."
        ),
    )
    hole_to_hole_pitch_tolerance_mm: float | None = Field(
        default=None,
        ge=0,
        strict=True,
        allow_inf_nan=False,
        description=(
            "Issue #10825: the fabricator's maximum deviation, in millimetres, "
            "of the relative PTH centre distance between two holes drilled in "
            "the same pass (a symmetric +/- band applied to every assessed "
            "mounting-hole pitch pair).  E.g. 0.05 turns a 10.08 mm nominal "
            "pitch into a finished 10.03-10.13 mm interval.  An individual "
            "hole's position tolerance is not this value.  Applies only to "
            "the spec's target fab (which must be a registered manufacturer "
            "profile), is read by the ``assembly_mounting_hole_fit`` preflight "
            "check, and requires ``hole_to_hole_pitch_tolerance_source``."
        ),
    )
    hole_to_hole_pitch_tolerance_source: str | None = Field(
        default=None,
        validate_default=True,
        description=(
            "Issue #10825: citation for ``hole_to_hole_pitch_tolerance_mm`` -- "
            "the fabricator document, version, page and table row.  Required "
            "(non-empty) whenever the tolerance is set; recorded in the "
            "export manifest."
        ),
    )

    @field_validator("hole_to_hole_pitch_tolerance_source")
    @classmethod
    def validate_pitch_tolerance_source(
        cls, source: str | None, info: ValidationInfo
    ) -> str | None:
        if (
            info.data.get("hole_to_hole_pitch_tolerance_mm") is not None
            and not (source or "").strip()
        ):
            raise ValueError("hole-to-hole pitch tolerance requires a non-empty process source")
        return source

    outline_process: Literal["cnc_regular", "cnc_precision", "vcut"] | None = Field(
        default=None,
        description=(
            "Issue #10929: the ordered board-outline process. Declaring it "
            "activates contracted-perimeter screening in `kct creepage`: the "
            "fabricator's published overall-dimension tolerance for that "
            "process is applied as an inward displacement of the external "
            "Edge.Cuts profile, and every conductor-to-edge row must clear its "
            "requirement at both the artwork and the contracted outline. "
            "Internal slots and cutouts stay at artwork geometry. `kct "
            "finished-width` applies the screen whenever a `<board edge>` pair "
            "is requested, defaulting to cnc_regular."
        ),
    )
    copper_to_profile_registration_mm: float | None = Field(
        default=None,
        ge=0,
        strict=True,
        allow_inf_nan=False,
        description=(
            "Issue #10929: a documented copper-to-profile registration "
            "guarantee, in millimetres -- the most the routed outside edge may "
            "lie inward of the artwork copper. Replaces the process tolerance "
            "as the contracted-perimeter displacement. Requires "
            "``copper_to_profile_registration_source``."
        ),
    )
    copper_to_profile_registration_source: str | None = Field(
        default=None,
        validate_default=True,
        description=(
            "Issue #10929: citation for ``copper_to_profile_registration_mm`` "
            "-- the fabricator document, order or ticket that guarantees it. "
            "Required (non-empty) whenever the guarantee is set."
        ),
    )

    @field_validator("copper_to_profile_registration_source")
    @classmethod
    def validate_registration_source(cls, source: str | None, info: ValidationInfo) -> str | None:
        if (
            info.data.get("copper_to_profile_registration_mm") is not None
            and not (source or "").strip()
        ):
            raise ValueError(
                "a declared copper-to-profile registration requires a non-empty "
                "copper_to_profile_registration_source"
            )
        return source

    finished_hole_guarantees: list[FinishedHoleGuarantee] | None = Field(
        default=None,
        description=(
            "Issue #10476: order-specific finished-hole intervals the "
            "fabricator documented for selected references.  For the "
            "holes each one covers it takes precedence over the general "
            "``finished_hole_tolerance_mm`` / ``finished_hole_tolerance_upper_mm``; "
            "other holes keep the general tolerance, and where several "
            "cover one reference the first declared applies.  Like the "
            "general tolerance it applies only to the spec's target fab, "
            "and it is read by the ``assembly_mounting_hole_fit`` preflight "
            "check."
        ),
    )
    pin_in_paste_pads: list[PinInPastePad] | None = Field(
        default=None,
        description=(
            "Issue #11275: plated through-hole pads ordered for pin-in-paste "
            "reflow, each named by its footprint's exact reference and pad "
            "number. The ``footprint_hole_land_overlap`` result of "
            "`kct export --via-land-overlap` reports a listed pad's stencil "
            "overlap as `pin_in_paste` instead of `undeclared`. A listed pad "
            "that matches nothing is ignored; the declaration checks no hole "
            "size or paste volume."
        ),
    )

    @field_validator("copper_weight", mode="before")
    @classmethod
    def validate_copper_weight(cls, v: Any) -> float | None:
        """Parse copper weight from int, float, or oz-bearing string."""
        if v is None:
            return None
        return _parse_copper_weight_oz(v)

    @field_validator("finished_hole_tolerance_source")
    @classmethod
    def validate_finished_hole_tolerance_source(
        cls, source: str | None, info: ValidationInfo
    ) -> str | None:
        if info.data.get("finished_hole_tolerance_mm") is not None and not (source or "").strip():
            raise ValueError(
                "a declared finished-hole tolerance requires a non-empty finished_hole_tolerance_source"
            )
        return source

    @field_validator("finished_hole_tolerance_upper_mm")
    @classmethod
    def validate_finished_hole_tolerance_upper(
        cls, upper: float | None, info: ValidationInfo
    ) -> float | None:
        if (
            upper is not None
            and not (info.data.get("finished_hole_tolerance_source") or "").strip()
        ):
            raise ValueError(
                "a declared finished-hole tolerance requires a non-empty finished_hole_tolerance_source"
            )
        return upper

    @field_validator("silkscreen_min_reference_height_mm", mode="before")
    @classmethod
    def validate_reference_height(cls, v: Any) -> Any:
        """Reject a non-finite, non-numeric or too-small designator height (#9448).

        Runs before coercion so a quoted ``'0.8'`` or ``true`` is rejected,
        matching ``resolve_declared_reference_height_for_pcb``.
        """
        from kicad_tools.manufacturers.base import (
            MIN_DECLARED_REFERENCE_HEIGHT_MM,
            is_valid_declared_reference_height,
        )

        if v is not None and not is_valid_declared_reference_height(v):
            raise ValueError(
                f"silkscreen_min_reference_height_mm must be a finite number >= "
                f"{MIN_DECLARED_REFERENCE_HEIGHT_MM} mm, got {v!r}"
            )
        return v

    @model_validator(mode="before")
    @classmethod
    def extract_copper_weight_from_layers(cls, data: Any) -> Any:
        """Promote copper_weight from layers dict to top-level field if nested."""
        if isinstance(data, dict):
            layers = data.get("layers")
            if isinstance(layers, dict) and "copper_weight" in layers:
                # Only promote if not already set at top level
                if "copper_weight" not in data or data["copper_weight"] is None:
                    data["copper_weight"] = layers.pop("copper_weight")
                else:
                    layers.pop("copper_weight")
        return data

    @model_validator(mode="before")
    @classmethod
    def extract_stackup_from_layers(cls, data: Any) -> Any:
        """Promote ``stackup`` from layers dict to top-level field if nested.

        Boards historically wrote::

            layers:
              preferred: 4
              stackup:
                - "F.Cu (signal)"
                - "In1.Cu (GND plane)"

        ``layers`` is typed ``dict[str, int]`` so a nested ``stackup`` list
        produces a Pydantic validation error. Promote it to the top-level
        ``stackup`` field for backwards compatibility.
        """
        if isinstance(data, dict):
            layers = data.get("layers")
            if isinstance(layers, dict) and "stackup" in layers:
                if "stackup" not in data or data["stackup"] is None:
                    data["stackup"] = layers.pop("stackup")
                else:
                    layers.pop("stackup")
        return data


class Compliance(SpecModel):
    """Compliance and certification requirements."""

    standards: list[str] | None = Field(
        default=None, description="Required standards (FCC, CE, etc.)"
    )
    rohs: bool = Field(default=True, description="RoHS compliance required")
    reach: bool = Field(default=False, description="REACH compliance required")
    ul: str | None = Field(default=None, description="UL certification requirements")


class Requirements(SpecModel):
    """All project requirements."""

    electrical: ElectricalRequirements | None = Field(
        default=None, description="Electrical requirements"
    )
    mechanical: MechanicalRequirements | None = Field(
        default=None, description="Mechanical requirements"
    )
    environmental: EnvironmentalRequirements | None = Field(
        default=None, description="Environmental requirements"
    )
    manufacturing: ManufacturingRequirements | None = Field(
        default=None, description="Manufacturing requirements"
    )
    compliance: Compliance | None = Field(default=None, description="Compliance requirements")


class ComponentSuggestion(SpecModel):
    """Component suggestion with preferences and rationale.

    Accepts two equivalent YAML shapes for ergonomic authoring:

    * Full form (preserves rationale/avoid)::

          regulator:
            preferred: ["LM7805", "TPS562201"]
            rationale: "Common, well-documented regulators"

    * Shorthand (bare string -> ``preferred: [<string>]``)::

          regulator: "LM7805 5V LDO"

    The shorthand is unwrapped by :meth:`unwrap_string_shorthand` so the
    canonical model still has a list-of-strings ``preferred`` field.
    """

    preferred: list[str] | None = Field(default=None, description="Preferred part numbers")
    rationale: str | None = Field(default=None, description="Reason for preference")
    avoid: list[str] | None = Field(default=None, description="Parts to avoid")

    @model_validator(mode="before")
    @classmethod
    def unwrap_string_shorthand(cls, data: Any) -> Any:
        """Allow a bare string to stand in for ``{preferred: [<string>]}``.

        This is symmetric with how the loader is permissive about
        single-element lists elsewhere -- it keeps board authors from
        having to write the full mapping for the common case of a
        one-line component note.
        """
        if isinstance(data, str):
            return {"preferred": [data]}
        return data


class BOMSuggestions(SpecModel):
    """BOM-related suggestions."""

    preferred_vendors: list[str] | None = Field(
        default=None, description="Preferred component vendors"
    )
    lifecycle_min_years: int | None = Field(
        default=None, description="Minimum lifecycle requirement in years"
    )
    cost_target: str | None = Field(default=None, description="Target BOM cost")


class LeadFormProfile(SpecModel):
    """Lead-forming geometry between the component body and the PCB bore (Issue #11491).

    ``kind="straight"`` declares an unformed straight lead (zero extra
    developed length, straight shank entering the bore).
    ``kind="two_bend_offset"`` declares a symmetric two-bend S-jog of equal
    centerline bend radius and bend angle shifting the lower shank laterally
    by ``transverse_offset_mm``.
    """

    kind: Literal["straight", "two_bend_offset"] = Field(
        ..., description="Lead form geometry kind ('straight' or 'two_bend_offset')"
    )
    bend_angle_deg: float | None = Field(
        default=None,
        gt=0,
        le=90,
        strict=True,
        allow_inf_nan=False,
        description="Angle of each bend from vertical, in degrees (0, 90].",
    )
    bend_radius_mm: float | None = Field(
        default=None,
        gt=0,
        strict=True,
        allow_inf_nan=False,
        description="Centerline bend radius of each bend, in millimetres.",
    )
    transverse_offset_mm: float | None = Field(
        default=None,
        gt=0,
        strict=True,
        allow_inf_nan=False,
        description="Total transverse centerline offset between upper and lower shanks, in millimetres.",
    )
    upper_straight_mm: float | None = Field(
        default=None,
        ge=0,
        strict=True,
        allow_inf_nan=False,
        description="Straight length below the body underside before the first bend, in millimetres.",
    )
    bend_plane: Literal["thickness", "width"] | None = Field(
        default=None,
        description="Cross-section axis lying in the bend plane (required for rectangular formed leads).",
    )
    bend_slot_angle_deg: float | None = Field(
        default=None,
        ge=0,
        le=180,
        strict=True,
        allow_inf_nan=False,
        description="Angle between the bend plane and the plated slot long axis for round leads, in degrees.",
    )
    source: str | None = Field(
        default=None,
        description="Drawing or forming-instruction citation (required for 'two_bend_offset').",
    )

    @model_validator(mode="after")
    def _validate_form(self) -> LeadFormProfile:
        if self.kind == "straight":
            bend_fields = (
                "bend_angle_deg",
                "bend_radius_mm",
                "transverse_offset_mm",
                "upper_straight_mm",
                "bend_plane",
                "bend_slot_angle_deg",
            )
            present = [name for name in bend_fields if getattr(self, name) is not None]
            if present:
                raise ValueError(
                    f"lead form kind 'straight' does not accept bend fields: {', '.join(present)}"
                )
            if self.source is not None and not self.source.strip():
                raise ValueError("lead form source, when provided, must be non-blank")
            return self

        missing = [
            name
            for name in ("bend_angle_deg", "bend_radius_mm", "transverse_offset_mm")
            if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(f"lead form kind 'two_bend_offset' requires {', '.join(missing)}")
        if not (self.source and self.source.strip()):
            raise ValueError(
                "lead form kind 'two_bend_offset' requires a non-blank source "
                "(forming drawing or mounting instruction)"
            )
        if self.upper_straight_mm is None:
            self.upper_straight_mm = 0.0

        assert self.bend_angle_deg is not None
        assert self.bend_radius_mm is not None
        assert self.transverse_offset_mm is not None
        cos_theta = (
            Decimal(0)
            if self.bend_angle_deg == 90
            else Decimal(str(math.cos(math.radians(self.bend_angle_deg))))
        )
        radius = Decimal(str(self.bend_radius_mm))
        offset = Decimal(str(self.transverse_offset_mm))
        min_offset = Decimal(2) * radius * (Decimal(1) - cos_theta)
        if offset < min_offset - Decimal("1e-12"):
            raise ValueError(
                f"transverse_offset_mm ({self.transverse_offset_mm} mm) is smaller than the "
                f"minimum offset 2*R*(1 - cos(theta)) ({float(min_offset):.4f} mm) "
                "required by two tangent bends"
            )
        return self


class LeadProfile(SpecModel):
    """Verified maximum lead dimensions for a part assignment (Issue #10299).

    Assembly preflight compares these against the *finished* plated hole
    of each matching reference's through-hole pads, so the values must be
    verified **maxima** -- taken from the part datasheet's package drawing
    or a measurement record -- and :attr:`source` must say which.  A
    round lead needs its maximum diameter; a rectangular lead needs its
    maximum width and thickness (preflight derives the required hole
    diameter from their diagonal via :meth:`required_diameter_mm`).
    """

    shape: Literal["round", "rectangular"] = Field(..., description="Lead cross-section shape")
    slot_angle_deg: float | None = Field(
        default=None,
        ge=0,
        le=180,
        strict=True,
        allow_inf_nan=False,
        description="Angle between the rectangular lead width and the slot long axis, in degrees.",
    )
    diameter_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Maximum lead diameter for a round lead, in millimetres.",
    )
    width_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Maximum lead width for a rectangular lead, in millimetres.",
    )
    thickness_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Maximum lead thickness for a rectangular lead, in millimetres.",
    )
    min_free_length_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Issue #11491: minimum free lead length from the component body underside, "
            "in millimetres."
        ),
    )
    standoff_mm: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Issue #11491: nominal height of the component body underside above front copper, "
            "in millimetres."
        ),
    )
    form: LeadFormProfile | None = Field(
        default=None,
        description="Issue #11491: optional lead-forming profile for reach and swept-bore checks.",
    )
    source: str = Field(
        ...,
        description=(
            "Where the dimensions were verified: a drawing/page reference or "
            "measurement record, e.g. 'STW70N60DM2 datasheet package drawing "
            "and dimensions, pp. 9-10'"
        ),
    )

    @model_validator(mode="after")
    def _validate_dimensions(self) -> LeadProfile:
        """Each shape takes exactly its own dimensions; source must be non-blank."""
        if self.shape == "round":
            if self.slot_angle_deg is not None:
                raise ValueError("slot_angle_deg describes the width axis of a rectangular lead")
            if self.diameter_mm is None:
                raise ValueError("lead shape 'round' requires diameter_mm")
            if self.width_mm is not None or self.thickness_mm is not None:
                raise ValueError(
                    "lead shape 'round' takes diameter_mm only; "
                    "width_mm/thickness_mm belong to shape 'rectangular'"
                )
        else:
            if self.width_mm is None or self.thickness_mm is None:
                raise ValueError("lead shape 'rectangular' requires width_mm and thickness_mm")
            if self.diameter_mm is not None:
                raise ValueError(
                    "lead shape 'rectangular' takes width_mm and thickness_mm; "
                    "diameter_mm belongs to shape 'round'"
                )
        if not (self.source and self.source.strip()):
            raise ValueError(
                "lead dimensions require a source (drawing/page reference or measurement record)"
            )
        if self.form is not None and self.form.kind == "two_bend_offset":
            if self.shape == "rectangular":
                if self.form.bend_plane is None:
                    raise ValueError(
                        "rectangular formed lead requires form.bend_plane ('thickness' or 'width')"
                    )
                if self.form.bend_slot_angle_deg is not None:
                    raise ValueError(
                        "form.bend_slot_angle_deg applies to round leads only; "
                        "rectangular leads use slot_angle_deg and form.bend_plane"
                    )
                in_plane_dim = (
                    self.thickness_mm if self.form.bend_plane == "thickness" else self.width_mm
                )
            else:
                if self.form.bend_plane is not None:
                    raise ValueError("form.bend_plane applies to rectangular leads only")
                in_plane_dim = self.diameter_mm
            assert in_plane_dim is not None and self.form.bend_radius_mm is not None
            half_dim = Decimal(str(in_plane_dim)) / Decimal(2)
            if Decimal(str(self.form.bend_radius_mm)) < half_dim:
                raise ValueError(
                    f"form.bend_radius_mm ({self.form.bend_radius_mm} mm) must be at least "
                    f"half the in-plane lead dimension ({float(half_dim):.3f} mm)"
                )
        return self

    def required_diameter_mm(self) -> float:
        """Diameter of the smallest round hole the centred lead can pass through.

        A round lead needs its maximum diameter; a rectangular lead needs the
        diagonal of its maximum width and thickness -- a centred rectangle
        only fits a round hole whose diameter clears that diagonal.
        """
        return float(self.required_diameter_decimal_mm())

    def required_diameter_decimal_mm(self) -> Decimal:
        """Calculate clearance against decimal hole and tolerance dimensions."""
        dimensions = [Decimal(str(x)) for x in self.max_dimensions_mm()]
        if self.shape == "round":
            return dimensions[0]
        width, thickness = dimensions
        return (width**2 + thickness**2).sqrt()

    def max_dimensions_mm(self) -> tuple[float, ...]:
        """The declared maximum dimensions, in declaration order."""
        if self.shape == "round":
            return (float(self.diameter_mm or 0.0),)
        return (float(self.width_mm or 0.0), float(self.thickness_mm or 0.0))


class WireTermination(SpecModel):
    """A soldered wire or ferrule landing on one plated through-hole pad (Issue #10473).

    A wire land has no placed part, so there is no ``bom_entries`` MPN whose
    lead could stand in for what enters the hole.  The designer names the pad
    by its exact KiCad reference and pad number and declares the maximum
    outside diameter of the prepared end that enters the hole: the widest
    part of the tinned conductor, or the ferrule barrel when one is fitted.
    Assembly preflight compares it with the finished hole like a round lead.
    The conductor's cross-sectional area, the insulation (jacket) diameter
    and a footprint's nominal wire description are not that dimension.

    A landing may be declared before its end is measured: without
    ``diameter_mm`` the pad stays unassessed.
    """

    ref: str = Field(
        ...,
        description=(
            "Exact KiCad reference designator of the landing footprint (e.g. 'J1'); not a range"
        ),
    )
    pad: str = Field(..., description="Exact KiCad pad number (e.g. '1' or 'A1')")
    diameter_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Maximum outside diameter of the prepared end that enters the "
            "hole, in millimetres: the tinned conductor at its widest, or the "
            "ferrule barrel when one is fitted.  Unset until verified."
        ),
    )
    source: str | None = Field(
        default=None,
        validate_default=True,
        description=(
            "Where the diameter was verified: a drawing/page reference or "
            "measurement record.  Required when ``diameter_mm`` is set."
        ),
    )

    @field_validator("ref")
    @classmethod
    def validate_reference(cls, ref: str) -> str:
        if not ref.strip():
            raise ValueError("a wire termination requires a reference designator")
        return ref.strip()

    @field_validator("pad", mode="before")
    @classmethod
    def normalize_pad(cls, value: Any) -> Any:
        """Accept the pad number as a string or integer, like ``BOMEntry.pad_leads`` keys."""
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("a wire termination requires a pad number (string or integer)")
        return value.strip()

    @field_validator("source")
    @classmethod
    def validate_source(cls, source: str | None, info: ValidationInfo) -> str | None:
        if info.data.get("diameter_mm") is not None and not (source or "").strip():
            raise ValueError(
                "a declared prepared diameter requires a non-empty source "
                "(drawing/page reference or measurement record)"
            )
        return source


class NoLeadPad(SpecModel):
    """A plated through-hole pad declared to have no inserted lead or wire (Issue #10812).

    A bare probe-only plated test point has no component lead and no soldered
    wire entering the hole, so there is no lead-fit dimension to verify.  The
    designer names the pad by its exact KiCad reference (or an explicit
    dash-separated reference range such as ``TP0-TP40``) and pad number, plus a
    non-empty ``source`` recording where it is documented that no hardware is
    installed there.  A reference prefix, BOM exclusion, or absent part number
    never excuses a pad automatically.
    """

    ref: str = Field(
        ...,
        description=(
            "Exact KiCad reference designator or explicit dash-separated range "
            "(e.g. 'TP0' or 'TP0-TP40'); never a prefix or wildcard."
        ),
    )
    pad: str = Field(..., description="Exact KiCad pad number (e.g. '1' or 'A1')")
    source: str = Field(
        ...,
        description=(
            "Where it is recorded that no hardware is installed in this pad "
            "(e.g. assembly drawing note, test-point plan, or design record)."
        ),
    )

    @field_validator("ref")
    @classmethod
    def validate_reference(cls, ref: str) -> str:
        if not ref.strip():
            raise ValueError("a no-lead pad declaration requires a reference designator")
        return ref.strip()

    @field_validator("pad", mode="before")
    @classmethod
    def normalize_pad(cls, value: Any) -> Any:
        """Accept the pad number as a string or integer, like ``WireTermination.pad``."""
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("a no-lead pad declaration requires a pad number (string or integer)")
        return value.strip()

    @field_validator("source")
    @classmethod
    def validate_source(cls, source: str) -> str:
        if not source.strip():
            raise ValueError(
                "a no-lead pad declaration requires a non-empty source "
                "(assembly drawing note or design record)"
            )
        return source


NO_CONNECT_EXPECTATION = "no-connect"


class FirmwarePin(SpecModel):
    """One package pin a firmware target expects on a named net or left unconnected.

    Two layouts can share a revision letter and a KiCad basename yet wire the
    same MCU pin differently, so the image selected for one must not be run on
    the other (Issue #11159).  ``ref`` and ``pin`` name the symbol pin and the
    footprint pad by the number they share; ``net`` is the signal the target
    reads or drives there, or ``no_connect`` records that it deliberately
    leaves the pin unused.  Declaring neither, or both, is an error.
    """

    ref: str = Field(..., description="Reference designator of the component (e.g. 'U1')")
    pin: str = Field(
        ...,
        description="Package pin number, as the symbol and the footprint both number it",
    )
    net: str | None = Field(
        default=None,
        description="Net the target expects on this pin; omit for an intentional no-connect",
    )
    no_connect: bool = Field(
        default=False,
        description="True when the target expects this pin intentionally unconnected",
    )

    @field_validator("ref")
    @classmethod
    def validate_reference(cls, ref: str) -> str:
        if not ref.strip():
            raise ValueError("a firmware pin declaration requires a reference designator")
        return ref.strip()

    @field_validator("pin", mode="before")
    @classmethod
    def normalize_pin(cls, value: Any) -> Any:
        """Accept the pin number as a string or integer, like ``WireTermination.pad``."""
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("a firmware pin declaration requires a pin number (string or integer)")
        return value.strip()

    @field_validator("net")
    @classmethod
    def validate_net(cls, net: str | None) -> str | None:
        if net is not None and not net.strip():
            raise ValueError("a firmware pin's net must be non-blank when set")
        return net.strip() if net is not None else None

    @model_validator(mode="after")
    def net_or_no_connect(self) -> FirmwarePin:
        if self.net is not None and self.no_connect:
            raise ValueError(
                f"firmware pin {self.ref} pin {self.pin}: declare net or no_connect, not both"
            )
        if self.net is None and not self.no_connect:
            raise ValueError(
                f"firmware pin {self.ref} pin {self.pin}: needs a net or no_connect: true"
            )
        return self

    @property
    def expected(self) -> str:
        """The declared state as a finding reports it: the net name, or ``no-connect``."""
        return self.net if self.net is not None else NO_CONNECT_EXPECTATION


class FirmwareTarget(SpecModel):
    """A named firmware image whose pin expectations are checked against a design."""

    name: str = Field(
        ...,
        description="Target name, selected explicitly by `kct validate --firmware-target`",
    )
    description: str | None = Field(
        default=None, description="What this image runs on, in the project's own words"
    )
    pins: list[FirmwarePin] = Field(
        default_factory=list,
        description="Pins only this target declares; `firmware.shared_pins` apply to every target",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str) -> str:
        if not name.strip():
            raise ValueError("a firmware target requires a name")
        return name.strip()


class FirmwareDeclarations(SpecModel):
    """Firmware-target pin declarations: a shared set plus one set per named target.

    Selecting a target never infers an image from the project basename or the
    revision letter; the operator names it.  The assembly a target belongs to
    is described separately by the project, not here.
    """

    shared_pins: list[FirmwarePin] | None = Field(
        default=None,
        description=("Pins every target declares identically, such as ADC, fault and gate inputs"),
    )
    targets: list[FirmwareTarget] = Field(
        ...,
        min_length=1,
        description="Named firmware targets, each with the pins it alone declares",
    )

    @model_validator(mode="after")
    def unique_pins(self) -> FirmwareDeclarations:
        names = [target.name for target in self.targets]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"duplicate firmware target names: {repeated}")
        shared = {(pin.ref, pin.pin) for pin in self.shared_pins or []}
        if len(shared) != len(self.shared_pins or []):
            raise ValueError("firmware shared_pins declares a pin more than once")
        for target in self.targets:
            own = {(pin.ref, pin.pin) for pin in target.pins}
            if overlap := shared & own:
                raise ValueError(
                    f"firmware target '{target.name}': {sorted(overlap)} are also shared pins"
                )
            if len(own) != len(target.pins):
                raise ValueError(
                    f"firmware target '{target.name}': a pin is declared more than once"
                )
        return self

    def pins_for(self, target: str) -> list[FirmwarePin]:
        """The shared pins plus the named target's own, in declaration order.

        Raises:
            ValueError: When no target carries that name.
        """
        for candidate in self.targets:
            if candidate.name == target:
                return [*(self.shared_pins or []), *candidate.pins]
        declared = ", ".join(candidate.name for candidate in self.targets)
        raise ValueError(f"no firmware target named {target!r}; declared: {declared}")


class SmdPasteAperture(SpecModel):
    """A stencil (solder-paste) aperture declared apart from its copper land (Issue #11021).

    ``width_mm`` and ``height_mm`` are the aperture's extents along the
    footprint-local X and Y axes.  ``shape``, ``x_mm`` and ``y_mm`` default to
    the owning pad's copper shape and centre, so a drawing that only gives a
    reduced aperture size needs no coordinates of its own.
    """

    width_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Aperture extent along the footprint-local X axis, in millimetres.",
    )
    height_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Aperture extent along the footprint-local Y axis, in millimetres.",
    )
    shape: Literal["rect", "roundrect", "oval", "circle"] | None = Field(
        default=None,
        description="Aperture shape; defaults to the owning pad's copper ``shape``.",
    )
    x_mm: float | None = Field(
        default=None,
        allow_inf_nan=False,
        strict=True,
        description="Aperture centre along the footprint-local X axis; defaults to the pad's.",
    )
    y_mm: float | None = Field(
        default=None,
        allow_inf_nan=False,
        strict=True,
        description="Aperture centre along the footprint-local Y axis; defaults to the pad's.",
    )

    @model_validator(mode="after")
    def _validate_aperture(self) -> SmdPasteAperture:
        if self.shape == "circle":
            _require_equal_circle_axes(self.width_mm, self.height_mm, "paste aperture")
        return self


class SmdLandRectangle(SpecModel):
    """A rectangle in the front-side footprint frame, centred at (x_mm, y_mm)."""

    x_mm: float = Field(strict=True, allow_inf_nan=False)
    y_mm: float = Field(strict=True, allow_inf_nan=False)
    width_mm: float = Field(gt=0, strict=True, allow_inf_nan=False)
    height_mm: float = Field(gt=0, strict=True, allow_inf_nan=False)

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        return (
            self.x_mm - self.width_mm / 2,
            self.y_mm - self.height_mm / 2,
            self.x_mm + self.width_mm / 2,
            self.y_mm + self.height_mm / 2,
        )


class SmdLandOutline(SpecModel):
    """Occupied copper is the union of the cited rectangles, including any interior gaps."""

    source: str = Field(pattern=r"\S")
    rectangles: list[SmdLandRectangle] = Field(min_length=1)


class SmdStencilWindow(SmdLandRectangle):
    """One independently dimensioned opening on a manufacturer's stencil drawing."""

    source: str = Field(pattern=r"\S")
    shape: Literal["rect", "circle", "oval", "roundrect"] = "rect"
    corner_radius_mm: float | None = Field(default=None, gt=0, strict=True, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_shape(self) -> SmdStencilWindow:
        if self.shape == "circle":
            _require_equal_circle_axes(self.width_mm, self.height_mm, "paste window")
        if self.shape == "roundrect":
            if (
                self.corner_radius_mm is None
                or self.corner_radius_mm > min(self.width_mm, self.height_mm) / 2
            ):
                raise ValueError(
                    "a roundrect window needs a corner_radius_mm within both half-extents"
                )
        elif self.corner_radius_mm is not None:
            raise ValueError("corner_radius_mm is only valid for a roundrect window")
        return self


SmdPasteTarget = SmdPasteAperture | Annotated[list[SmdStencilWindow], Field(min_length=1)]


class SmdPadTarget(SpecModel):
    """One numbered copper land of a multi-pad SMD part, in footprint-local millimetres (Issue #11021).

    The frame is the unflipped front-side footprint frame (``+X`` right,
    ``+Y`` down), the same frame the manufacturer's recommended PCB layout
    uses, keyed by the KiCad pad number.  ``width_mm`` and ``height_mm`` are
    the land's extents along the local X and Y axes.  An optional ``paste``
    declares a separate stencil aperture for this land.
    """

    shape: Literal["rect", "roundrect", "oval", "circle"] = Field(
        ...,
        description="Expected copper land shape (e.g. 'rect', 'roundrect').",
    )
    x_mm: float = Field(
        ...,
        allow_inf_nan=False,
        strict=True,
        description="Land centre along the footprint-local X axis, in millimetres.",
    )
    y_mm: float = Field(
        ...,
        allow_inf_nan=False,
        strict=True,
        description="Land centre along the footprint-local Y axis, in millimetres.",
    )
    width_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Land extent along the footprint-local X axis, in millimetres.",
    )
    height_mm: float = Field(
        ...,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Land extent along the footprint-local Y axis, in millimetres.",
    )
    paste: SmdPasteTarget | None = Field(
        default=None,
        description=(
            "Separate stencil aperture for this land; omitted when the drawing "
            "gives no paste dimensions."
        ),
    )

    @model_validator(mode="after")
    def _validate_target(self) -> SmdPadTarget:
        if self.shape == "circle":
            _require_equal_circle_axes(self.width_mm, self.height_mm, "pad target")
        if "outline" in (self.model_extra or {}):
            raise ValueError("a compound outline supplies its own copper geometry")
        if (
            isinstance(self.paste, SmdPasteAperture)
            and self.paste.shape is None
            and self.shape == "circle"
        ):
            _require_equal_circle_axes(self.paste.width_mm, self.paste.height_mm, "paste aperture")
        return self


class SmdCompoundPadTarget(SpecModel):
    """A single numbered land whose copper is described by the source outline."""

    outline: SmdLandOutline
    paste: SmdPasteTarget | None = None

    @model_validator(mode="after")
    def _validate_outline(self) -> SmdCompoundPadTarget:
        if {"shape", "x_mm", "y_mm", "width_mm", "height_mm"}.intersection(self.model_extra or {}):
            raise ValueError("declare the copper with either an outline or simple pad dimensions")
        return self

    def bounding_pad(self) -> SmdPadTarget:
        """Bounding frame for the defaults of a legacy single-aperture declaration."""
        bounds = [rectangle.bounds for rectangle in self.outline.rectangles]
        left, top = min(b[0] for b in bounds), min(b[1] for b in bounds)
        right, bottom = max(b[2] for b in bounds), max(b[3] for b in bounds)
        return SmdPadTarget(
            shape="rect",
            x_mm=(left + right) / 2,
            y_mm=(top + bottom) / 2,
            width_mm=right - left,
            height_mm=bottom - top,
        )


SmdNumberedPad = SmdPadTarget | SmdCompoundPadTarget


def _require_equal_circle_axes(width_mm: float, height_mm: float, what: str) -> None:
    """A circular target must have equal extents on both axes (within 0.001 mm)."""
    if abs(Decimal(str(width_mm)) - Decimal(str(height_mm))) > Decimal("0.001"):
        raise ValueError(
            f"SMD land pattern {what} with shape 'circle' requires equal width and height "
            f"({width_mm} vs {height_mm})"
        )


def _pad_boxes_overlap(
    a: SmdPadTarget | SmdLandRectangle, b: SmdPadTarget | SmdLandRectangle
) -> bool:
    """True when two lands' bounding boxes overlap by more than 0.001 mm on both axes."""
    tol = Decimal("0.001")
    ax0 = Decimal(str(a.x_mm)) - Decimal(str(a.width_mm)) / 2
    ax1 = Decimal(str(a.x_mm)) + Decimal(str(a.width_mm)) / 2
    bx0 = Decimal(str(b.x_mm)) - Decimal(str(b.width_mm)) / 2
    bx1 = Decimal(str(b.x_mm)) + Decimal(str(b.width_mm)) / 2
    ay0 = Decimal(str(a.y_mm)) - Decimal(str(a.height_mm)) / 2
    ay1 = Decimal(str(a.y_mm)) + Decimal(str(a.height_mm)) / 2
    by0 = Decimal(str(b.y_mm)) - Decimal(str(b.height_mm)) / 2
    by1 = Decimal(str(b.y_mm)) + Decimal(str(b.height_mm)) / 2
    overlap_x = min(ax1, bx1) - max(ax0, bx0)
    overlap_y = min(ay1, by1) - max(ay0, by0)
    return overlap_x > tol and overlap_y > tol


LandBox = tuple[Decimal, Decimal, Decimal, Decimal]
"""A land's axis-aligned bounding box in the footprint-local frame: ``(x0, x1, y0, y1)``."""

_LAND_ADJACENT_TOL = Decimal("0.001")


def land_box(x: Decimal, y: Decimal, width: Decimal, height: Decimal) -> LandBox:
    """The bounding box of a land centred at ``(x, y)`` with extents ``width x height``."""
    return (x - width / 2, x + width / 2, y - height / 2, y + height / 2)


def adjacent_land_gap(a: LandBox, b: LandBox) -> Decimal | None:
    """Edge-to-edge gap, in millimetres, between two axis-aligned lands that face each other (Issue #11162).

    Two lands are adjacent when their bounding-box projections overlap on one
    axis by more than 0.001 mm while the lands are separated on the other; the
    gap is the distance between the facing edges along the axis they are
    separated on.  Lands that overlap on both axes report their overlap as a
    negative gap so any positive lower bound fails.  Corner-diagonal pairs --
    separated on both axes, or overlapping by no more than the tolerance --
    are not adjacent and return ``None``.
    """
    sep_x = max(a[0], b[0]) - min(a[1], b[1])
    sep_y = max(a[2], b[2]) - min(a[3], b[3])
    if sep_x <= 0 and sep_y <= 0:
        return max(sep_x, sep_y)
    if -sep_x > _LAND_ADJACENT_TOL:
        return sep_y
    if -sep_y > _LAND_ADJACENT_TOL:
        return sep_x
    return None


def adjacent_land_gaps(boxes: list[tuple[str, LandBox]]) -> list[tuple[str, str, Decimal]]:
    """Measure pairs with an unobstructed stretch of facing edges, in pad order."""
    visible: set[tuple[int, int]] = set()
    for axis, cross in ((0, 2), (2, 0)):
        # Look from each pad's positive edge towards the nearest lands first.
        ordered = sorted(range(len(boxes)), key=lambda index: boxes[index][1][axis])
        for i, (_, origin) in enumerate(boxes):
            edge = origin[axis + 1]
            open_runs = [(origin[cross], origin[cross + 1])]
            near_plane: Decimal | None = None
            plane_runs = open_runs
            for j in ordered:
                target = boxes[j][1]
                if i == j or target[axis + 1] <= edge:
                    continue
                if target[axis] != near_plane:
                    if not open_runs:
                        break
                    near_plane, plane_runs = target[axis], open_runs
                low, high = target[cross], target[cross + 1]
                if high <= origin[cross] or low >= origin[cross + 1]:
                    continue
                if target[axis] > edge and any(
                    min(end, high) - max(start, low) > _LAND_ADJACENT_TOL
                    for start, end in plane_runs
                ):
                    visible.add((min(i, j), max(i, j)))
                # A nearer pad blocks only the part of the face that it covers.
                remaining = []
                for start, end in open_runs:
                    if start < low:
                        remaining.append((start, min(end, low)))
                    if high < end:
                        remaining.append((max(start, high), end))
                open_runs = remaining

    gaps = []
    for i, (first_number, first) in enumerate(boxes):
        for j in range(i + 1, len(boxes)):
            second_number, second = boxes[j]
            gap = adjacent_land_gap(first, second)
            if gap is not None and (gap <= 0 or (i, j) in visible):
                gaps.append((first_number, second_number, gap))
    return gaps


SMD_LIMITED_DIMENSIONS = ("pad_depth", "pad_width", "inner_gap", "outer_span")
SMD_NUMBERED_DIMENSIONS = ("land_width", "land_length", "adjacent_gap")


class SmdDrawingLimits(SpecModel):
    """Per-dimension inclusive limits a manufacturer drawing gives for a two-terminal land pattern (Issue #11122).

    Each optional entry is the window, in millimetres, the drawing permits for
    that copper dimension, cited by the owning pattern's ``source``.  A
    dimension without an entry stays nominal-only: assembly preflight keeps
    comparing it with the pattern's nominal within ``+/-0.001 mm``.
    """

    pad_depth: DimensionLimits | None = Field(
        default=None,
        description="Allowed land extent along the terminal axis, in millimetres (inclusive).",
    )
    pad_width: DimensionLimits | None = Field(
        default=None,
        description=(
            "Allowed transverse land width perpendicular to the terminal axis, "
            "in millimetres (inclusive)."
        ),
    )
    inner_gap: DimensionLimits | None = Field(
        default=None,
        description=(
            "Allowed copper-to-copper gap between the two lands along the terminal axis, "
            "in millimetres (inclusive)."
        ),
    )
    outer_span: DimensionLimits | None = Field(
        default=None,
        description=(
            "Allowed outer copper-to-copper extent along the terminal axis, "
            "in millimetres (inclusive)."
        ),
    )

    @model_validator(mode="after")
    def _validate_declares_one_dimension(self) -> SmdDrawingLimits:
        if all(getattr(self, name) is None for name in SMD_LIMITED_DIMENSIONS):
            raise ValueError(
                "SMD land pattern drawing_limits must declare at least one of "
                "pad_depth, pad_width, inner_gap and outer_span"
            )
        return self


class SmdLandDimensionLimit(SpecModel):
    """The inclusive bounds a source specifies for a numbered-land dimension."""

    min_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    max_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)

    @model_validator(mode="after")
    def _validate_bounds(self) -> SmdLandDimensionLimit:
        if self.min_mm is None and self.max_mm is None:
            raise ValueError("a land dimension limit requires min_mm or max_mm")
        if self.min_mm is not None and self.max_mm is not None and self.min_mm > self.max_mm:
            raise ValueError("limits require min_mm <= max_mm")
        return self


class SmdNumberedLimits(SpecModel):
    """Per-dimension inclusive limits for a numbered land pattern (Issue #11162).

    ``land_width`` limits each land's shorter bounding-box extent and
    ``land_length`` its longer one, both in the footprint-local frame.
    ``adjacent_gap`` limits the edge-to-edge copper gap of every adjacent pair
    of lands with an exposed stretch of facing edges, measured along their
    separation axis (see :func:`adjacent_land_gaps`). The same model serves a numbered pattern's
    ``drawing_limits`` (the manufacturer's windows, cited by the pattern's
    ``source``) and its ``project_limits`` (the design's own constraint, cited
    by ``project_limits_source``); the two are never merged.
    """

    land_width: SmdLandDimensionLimit | None = Field(
        default=None,
        description="Allowed shorter bounding-box extent of each land, in millimetres (inclusive).",
    )
    land_length: SmdLandDimensionLimit | None = Field(
        default=None,
        description="Allowed longer bounding-box extent of each land, in millimetres (inclusive).",
    )
    adjacent_gap: SmdLandDimensionLimit | None = Field(
        default=None,
        description=(
            "Allowed gap between unobstructed facing land edges, in millimetres (inclusive)."
        ),
    )

    @model_validator(mode="after")
    def _validate_declares_one_dimension(self) -> SmdNumberedLimits:
        if all(getattr(self, name) is None for name in SMD_NUMBERED_DIMENSIONS):
            raise ValueError(
                "SMD land pattern numbered limits must declare at least one of "
                "land_width, land_length and adjacent_gap"
            )
        return self


class SmdLandPattern(SpecModel):
    """Source-attributed SMD land pattern for an exact BOM MPN (Issues #10505, #11021, #11122).

    Two mutually exclusive forms exist:

    * **Two-terminal** (Issue #10505): ``pad_shape``, ``pad_depth_mm``,
      ``pad_width_mm`` and ``pitch_mm`` (center-to-center spacing) and/or
      ``outer_span_mm`` (outer copper-to-copper extent along the terminal
      axis).  For two equal pads along the terminal axis,
      ``outer_span_mm = pitch_mm + pad_depth_mm``.  Issue #11122 lets it
      also declare the drawing's per-dimension ``drawing_limits`` and a
      conditional ``fab_edge_allowance_mm``.
    * **Numbered pads** (Issue #11021): ``pads`` keyed by normalized
      non-empty KiCad pad number (string or integer YAML key), each with an
      expected ``shape``, footprint-local centre ``x_mm``/``y_mm`` and local
      extents ``width_mm``/``height_mm``, for parts whose pin-number-to-land
      association a scalar pitch cannot express.  An optional pattern-level
      ``paste`` aperture is the stencil default for every pad that declares
      none of its own.  Issue #11162 lets it also declare numbered-form
      ``drawing_limits`` (``land_width``, ``land_length``, ``adjacent_gap``),
      a separately sourced ``project_limits`` block of the same shape and a
      conditional ``fab_edge_allowance_mm``.

    Mixing the two forms is rejected.  ``source`` must identify the
    manufacturer drawing and page.
    """

    pad_shape: Literal["rect", "roundrect", "oval", "circle"] | None = Field(
        default=None,
        description="Expected copper pad shape for both terminals (e.g. 'rect', 'roundrect').",
    )
    pad_depth_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Expected pad extent along the terminal axis, in millimetres.",
    )
    pad_width_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description="Expected transverse pad width perpendicular to the terminal axis, in mm.",
    )
    pitch_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Expected center-to-center pad pitch along the terminal axis, in millimetres. "
            "Derived as ``outer_span_mm - pad_depth_mm`` when omitted."
        ),
    )
    outer_span_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Expected outer copper-to-copper span along the terminal axis, in millimetres. "
            "Derived as ``pitch_mm + pad_depth_mm`` when omitted."
        ),
    )
    pads: dict[str, SmdNumberedPad] | None = Field(
        default=None,
        description=(
            "Issue #11021: numbered per-pad copper lands keyed by KiCad pad number, "
            "for multi-pad SMD parts.  Exclusive with the two-terminal fields."
        ),
    )
    paste: SmdPasteAperture | None = Field(
        default=None,
        description=(
            "Issue #11021: stencil aperture every numbered pad uses unless it "
            "declares its own ``paste``."
        ),
    )
    drawing_limits: SmdDrawingLimits | SmdNumberedLimits | None = Field(
        default=None,
        description=(
            "Issue #11122: the per-dimension inclusive limits the manufacturer "
            "drawing gives for the two-terminal lands (``pad_depth``, "
            "``pad_width``, ``inner_gap``, ``outer_span``), cited by ``source``. "
            "Each declared nominal must sit inside its limit.  Assembly preflight "
            "checks the placed copper of both lands against each declared limit "
            "and keeps the nominal comparison for the others.  Issue #11162: a "
            "numbered pattern declares the numbered-form dimensions "
            "``land_width``, ``land_length`` and ``adjacent_gap`` instead."
        ),
    )
    project_limits: SmdNumberedLimits | None = Field(
        default=None,
        description=(
            "Issue #11162: a numbered pattern's own design or assembly "
            "constraint on the same dimensions as its ``drawing_limits``, "
            "cited by ``project_limits_source``.  Kept as separate records "
            "from the manufacturer's limits: a drawing maximum and a project "
            "minimum on one dimension are both checked.  Numbered form only."
        ),
    )
    project_limits_source: str | None = Field(
        default=None,
        description=(
            "Issue #11162: where ``project_limits`` comes from, e.g. the design "
            "review note or assembly guideline.  Required when ``project_limits`` "
            "is set."
        ),
    )
    fab_edge_allowance_mm: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        description=(
            "Issue #11122: the most each copper land edge may be assumed to move, "
            "inward or outward, during fabrication, in millimetres.  A board-order "
            "assumption until the supplier accepts it, never a verified guarantee: "
            "every finished land extent and the outer span then spans artwork "
            "+/- 2x this value, and so does the inner gap.  Assembly preflight "
            "reports a second, conditional finished-copper result against the "
            "``drawing_limits`` (and, for a numbered pattern, its "
            "``project_limits``).  Requires ``fab_edge_allowance_source``."
        ),
    )
    fab_edge_allowance_source: str | None = Field(
        default=None,
        description=(
            "Issue #11122: where the edge allowance comes from: a quotation, a "
            "fabricator capability, or the engineer's assumption pending quotation. "
            "Required when ``fab_edge_allowance_mm`` is set."
        ),
    )
    source: str = Field(
        ...,
        description=(
            "Manufacturer drawing and page reference where the land pattern was taken, "
            "e.g. 'Stackpole RHC series, page 2'."
        ),
    )

    @field_validator("pads", mode="before")
    @classmethod
    def _normalize_pad_keys(cls, value: Any) -> Any:
        """Accept pad numbers as strings or integers, like ``BOMEntry.pad_leads`` keys."""
        if not isinstance(value, dict):
            return value
        normalized: dict[str, Any] = {}
        for key, target in value.items():
            if type(key) is int:
                key = str(key)
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    "SMD land pattern pads must be keyed by non-empty pad numbers "
                    "(string or integer)"
                )
            key = key.strip()
            if key in normalized:
                raise ValueError(f"duplicate pad number {key!r} in SMD land pattern pads")
            normalized[key] = target
        return normalized

    @field_validator("pads")
    @classmethod
    def _validate_pads_nonempty(
        cls, pads: dict[str, SmdNumberedPad] | None
    ) -> dict[str, SmdNumberedPad] | None:
        if pads is not None and not pads:
            raise ValueError("SMD land pattern pads must declare at least one pad")
        return pads

    @model_validator(mode="after")
    def _validate_land_pattern(self) -> SmdLandPattern:
        """Require non-blank source, one declaration form and non-overlapping lands."""
        if not (self.source and self.source.strip()):
            raise ValueError(
                "SMD land pattern requires a non-empty source (manufacturer drawing and page)"
            )
        if self.pads is not None:
            return self._validate_numbered_pads()
        if self.project_limits is not None:
            raise ValueError("project_limits requires a numbered pads declaration")

        if self.paste is not None:
            raise ValueError("a pattern-level paste aperture requires a numbered pads declaration")
        pad_shape, depth_mm, width_mm = self.pad_shape, self.pad_depth_mm, self.pad_width_mm
        if pad_shape is None or depth_mm is None or width_mm is None:
            missing = [
                name
                for name, value in (
                    ("pad_shape", pad_shape),
                    ("pad_depth_mm", depth_mm),
                    ("pad_width_mm", width_mm),
                )
                if value is None
            ]
            raise ValueError(
                f"SMD land pattern requires {', '.join(missing)} or a numbered pads declaration"
            )
        if self.pitch_mm is None and self.outer_span_mm is None:
            raise ValueError("SMD land pattern requires pitch_mm, outer_span_mm, or both")

        depth = Decimal(str(depth_mm))
        width = Decimal(str(width_mm))
        if pad_shape == "circle" and abs(depth - width) > Decimal("0.001"):
            raise ValueError(
                f"SMD land pattern with pad_shape 'circle' requires equal pad_depth_mm "
                f"({depth_mm}) and pad_width_mm ({width_mm})"
            )

        if self.pitch_mm is not None and self.outer_span_mm is not None:
            implied_outer = Decimal(str(self.pitch_mm)) + depth
            declared_outer = Decimal(str(self.outer_span_mm))
            if abs(declared_outer - implied_outer) > Decimal("0.001"):
                raise ValueError(
                    f"outer_span_mm ({self.outer_span_mm}) is inconsistent with "
                    f"pitch_mm + pad_depth_mm ({float(implied_outer):.3f})"
                )

        pitch = self.resolved_pitch_decimal_mm()
        if pitch <= depth:
            raise ValueError(
                "pitch_mm must exceed pad_depth_mm (outer_span_mm must exceed "
                "2 * pad_depth_mm) so the two pads do not overlap"
            )
        self._validate_fab_edge_allowance()
        self._validate_drawing_limits(depth, width, pitch)
        return self

    def _validate_fab_edge_allowance_source(self) -> None:
        """An edge allowance names where it comes from."""
        if (
            self.fab_edge_allowance_mm is not None
            and not (self.fab_edge_allowance_source or "").strip()
        ):
            raise ValueError("fab_edge_allowance_mm requires a non-empty fab_edge_allowance_source")

    def _validate_fab_edge_allowance(self) -> None:
        """An allowance is sourced, and has drawing limits to test the finished copper against."""
        self._validate_fab_edge_allowance_source()
        if self.fab_edge_allowance_mm is not None and self.drawing_limits is None:
            raise ValueError(
                "fab_edge_allowance_mm requires drawing_limits: finished copper can only "
                "be checked against declared drawing limits"
            )

    def _validate_drawing_limits(self, depth: Decimal, width: Decimal, pitch: Decimal) -> None:
        """Each declared limit must contain the nominal it limits."""
        limits = self.drawing_limits
        if limits is None:
            return
        if isinstance(limits, SmdNumberedLimits):
            raise ValueError(
                "SMD land pattern drawing_limits for a two-terminal land pattern may only "
                "declare pad_depth, pad_width, inner_gap and outer_span; land_width, "
                "land_length and adjacent_gap require a numbered pads declaration"
            )
        nominals: dict[str, Decimal] = {
            "pad_depth": depth,
            "pad_width": width,
            "inner_gap": pitch - depth,
            "outer_span": self.resolved_outer_span_decimal_mm(),
        }
        for name in SMD_LIMITED_DIMENSIONS:
            limit = getattr(limits, name)
            if limit is None:
                continue
            nominal = nominals[name]
            if not Decimal(str(limit.min_mm)) <= nominal <= Decimal(str(limit.max_mm)):
                raise ValueError(
                    f"drawing_limits.{name} ({limit.min_mm}-{limit.max_mm} mm) must contain "
                    f"the declared nominal ({float(nominal):g} mm)"
                )

    def _validate_numbered_pads(self) -> SmdLandPattern:
        pads = self.pads
        assert pads is not None
        two_terminal = [
            name
            for name, value in (
                ("pad_shape", self.pad_shape),
                ("pad_depth_mm", self.pad_depth_mm),
                ("pad_width_mm", self.pad_width_mm),
                ("pitch_mm", self.pitch_mm),
                ("outer_span_mm", self.outer_span_mm),
            )
            if value is not None
        ]
        if two_terminal:
            raise ValueError(
                "SMD land pattern declares numbered pads; two-terminal fields must be "
                f"omitted: {', '.join(two_terminal)}"
            )
        drawing = self.drawing_limits
        if drawing is not None and not isinstance(drawing, SmdNumberedLimits):
            declared = [
                name for name in SMD_LIMITED_DIMENSIONS if getattr(drawing, name) is not None
            ]
            raise ValueError(
                "SMD land pattern declares numbered pads; drawing_limits may only declare "
                "land_width, land_length and adjacent_gap, not the two-terminal dimensions "
                f"({', '.join(declared)})"
            )
        if self.project_limits is not None and not (self.project_limits_source or "").strip():
            raise ValueError("project_limits requires a non-empty project_limits_source")
        self._validate_fab_edge_allowance_source()
        if (
            self.fab_edge_allowance_mm is not None
            and drawing is None
            and self.project_limits is None
        ):
            raise ValueError(
                "fab_edge_allowance_mm requires drawing_limits or project_limits: finished "
                "copper can only be checked against declared limits"
            )
        items = list(pads.items())
        for index, (first_number, first) in enumerate(items):
            for second_number, second in items[index + 1 :]:
                first_boxes = (
                    first.outline.rectangles if isinstance(first, SmdCompoundPadTarget) else [first]
                )
                second_boxes = (
                    second.outline.rectangles
                    if isinstance(second, SmdCompoundPadTarget)
                    else [second]
                )
                if any(_pad_boxes_overlap(a, b) for a in first_boxes for b in second_boxes):
                    raise ValueError(
                        f"SMD land pattern pads {first_number} and {second_number} overlap"
                    )
        self._validate_numbered_limits(drawing, "drawing_limits")
        self._validate_numbered_limits(self.project_limits, "project_limits")
        paste = self.paste
        if (
            paste is not None
            and paste.shape is None
            and any(
                isinstance(target, SmdPadTarget)
                and target.paste is None
                and target.shape == "circle"
                for target in pads.values()
            )
        ):
            _require_equal_circle_axes(paste.width_mm, paste.height_mm, "paste aperture")
        return self

    def _validate_numbered_limits(self, limits: SmdNumberedLimits | None, field: str) -> None:
        """Each declared numbered-form limit must contain every nominal it limits (Issue #11162).

        Nominals come from the declared lands: each pad's shorter and longer
        extent, and the gap of every adjacent pair computed by the same rule
        the placed copper is measured with.
        """
        if limits is None:
            return
        pads = self.pads
        assert pads is not None
        ordered = list(pads.items())
        widths: list[tuple[str, Decimal]] = []
        lengths: list[tuple[str, Decimal]] = []
        boxes: list[tuple[str, LandBox]] = []
        for number, member in ordered:
            target = member if isinstance(member, SmdPadTarget) else member.bounding_pad()
            width, height = Decimal(str(target.width_mm)), Decimal(str(target.height_mm))
            widths.append((f"pad {number}", min(width, height)))
            lengths.append((f"pad {number}", max(width, height)))
            boxes.append(
                (
                    number,
                    land_box(Decimal(str(target.x_mm)), Decimal(str(target.y_mm)), width, height),
                )
            )
        gaps = [(f"gap {first}-{second}", gap) for first, second, gap in adjacent_land_gaps(boxes)]
        for name, nominals in (
            ("land_width", widths),
            ("land_length", lengths),
            ("adjacent_gap", gaps),
        ):
            limit: SmdLandDimensionLimit | None = getattr(limits, name)
            if limit is None:
                continue
            lower = Decimal(str(limit.min_mm)) if limit.min_mm is not None else None
            upper = Decimal(str(limit.max_mm)) if limit.max_mm is not None else None
            for label, nominal in nominals:
                if (lower is not None and nominal < lower) or (
                    upper is not None and nominal > upper
                ):
                    if lower is None:
                        window = f"<= {upper}"
                    elif upper is None:
                        window = f">= {lower}"
                    else:
                        window = f"{lower}-{upper}"
                    raise ValueError(
                        f"{field}.{name} ({window} mm) must contain "
                        f"the declared nominal of {label} ({float(nominal):g} mm)"
                    )

    @property
    def mode(self) -> Literal["pads", "two_terminal"]:
        """Which declaration form this pattern uses."""
        return "pads" if self.pads is not None else "two_terminal"

    @property
    def declares_paste(self) -> bool:
        """True when any numbered pad has a stencil target (its own or the pattern default)."""
        return self.paste is not None or any(
            target.paste is not None for target in (self.pads or {}).values()
        )

    def effective_paste(self, pad_number: str) -> SmdPasteTarget | None:
        """The stencil target for one numbered pad: its own, else the pattern default."""
        target = (self.pads or {}).get(pad_number)
        if target is not None and target.paste is not None:
            return target.paste
        return self.paste

    def resolved_pitch_decimal_mm(self) -> Decimal:
        """Exact decimal center-to-center pad pitch along the terminal axis."""
        if self.pitch_mm is not None:
            return Decimal(str(self.pitch_mm))
        return Decimal(str(self.outer_span_mm)) - Decimal(str(self.pad_depth_mm))

    def resolved_outer_span_decimal_mm(self) -> Decimal:
        """Exact decimal outer copper span along the terminal axis."""
        if self.outer_span_mm is not None:
            return Decimal(str(self.outer_span_mm))
        return Decimal(str(self.pitch_mm)) + Decimal(str(self.pad_depth_mm))

    def resolved_pitch_mm(self) -> float:
        """Center-to-center pad pitch along the terminal axis, in millimetres."""
        return float(self.resolved_pitch_decimal_mm())

    def resolved_outer_span_mm(self) -> float:
        """Outer copper span along the terminal axis, in millimetres."""
        return float(self.resolved_outer_span_decimal_mm())


class MountingHoleDeclaration(SpecModel):
    """A manufacturer's PC-board mounting-hole pattern for a part assignment (Issue #10476).

    A snap-in or similar termination is specified by the finished holes its
    package drawing requires, not by a lead a hole must clear.  The
    declaration names the numbered plated through-hole pads, the
    inclusive finished-hole diameter limits and, for a pair of pads, optional
    inclusive limits on their centre-to-centre pitch.
    :attr:`source` must cite the drawing.  Assembly preflight compares the
    nominal drill and each evidenced end of the fabricator's finished-hole
    interval with the diameter limits, and the nominal pitch between the
    two holes with the pitch limits, independently of ``lead``.
    """

    pads: list[str] = Field(
        ...,
        min_length=1,
        description="KiCad pad numbers covered by the same finished-hole diameter limits.",
    )
    hole_diameter: DimensionLimits = Field(
        ..., description="Allowed finished-hole diameter of each pad, in millimetres (inclusive)."
    )
    pitch: DimensionLimits | None = Field(
        default=None,
        description=(
            "Allowed centre-to-centre distance of the two holes, in millimetres "
            "(inclusive).  Omit it when the drawing gives no pitch tolerance; "
            "the pitch is then not assessed. A pitch declaration requires exactly two pads."
        ),
    )
    source: str = Field(
        ...,
        description="Where the hole pattern was verified: the package drawing's document and page.",
    )

    @field_validator("pads", mode="before")
    @classmethod
    def _normalize_pad_numbers(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [str(item) if type(item) is int else item for item in value]

    @field_validator("pads")
    @classmethod
    def _validate_pads(cls, pads: list[str]) -> list[str]:
        if any(not isinstance(pad, str) or not pad.strip() for pad in pads):
            raise ValueError("mounting_holes pads must be non-empty pad numbers")
        if len(set(pads)) != len(pads):
            raise ValueError("mounting_holes requires distinct pad numbers")
        return pads

    @model_validator(mode="after")
    def _validate_pitch_pair(self) -> MountingHoleDeclaration:
        if self.pitch is not None and len(self.pads) != 2:
            raise ValueError("mounting_holes pitch requires exactly two pad numbers")
        return self

    @field_validator("source")
    @classmethod
    def _validate_source(cls, source: str) -> str:
        if not source.strip():
            raise ValueError("mounting_holes requires a source (drawing document and page)")
        return source


class StraightLeadPitch(SpecModel):
    """Free pitch of two straight round component leads, measured before insertion."""

    pads: tuple[str, str]
    pitch: DimensionLimits
    source: str

    @field_validator("pads", mode="before")
    @classmethod
    def _normalize_pair(cls, pads: Any) -> Any:
        if isinstance(pads, (list, tuple)):
            return tuple(str(p).strip() if type(p) in (int, str) else p for p in pads)
        return pads

    @model_validator(mode="after")
    def _validate_pair(self) -> StraightLeadPitch:
        if not all(self.pads) or self.pads[0] == self.pads[1]:
            raise ValueError("lead_pitch requires two distinct non-empty pad numbers")
        if not self.source.strip():
            raise ValueError("lead_pitch requires a source for the component pitch interval")
        return self


class BOMEntry(SpecModel):
    """Per-reference BOM mapping for explicit part assignment.

    Allows the project spec to declare exact MPN and LCSC part numbers
    for specific reference designators, overriding whatever the schematic
    symbol properties may (or may not) contain.

    The ``ref`` field accepts comma-separated designators and ranges, such
    as ``"R30,R32,R36-R38"``.
    """

    ref: str = Field(..., description="Reference designators or ranges (e.g. 'R30,R32,R36-R38')")
    part: str = Field(..., description="Manufacturer Part Number (MPN)")
    source: str = Field(default="LCSC", description="Supplier name (e.g. 'LCSC', 'Digikey')")
    lcsc: str | None = Field(default=None, description="Explicit LCSC part number if known")
    exempt: Literal["consigned", "hand_solder", "dnp_by_intent"] | None = Field(
        default=None,
        description=(
            "Declare this ref deliberately not an LCSC-sourced part so the "
            "unverifiable-LCSC gate (tapeout Gate 4) accepts it (issue #8261)"
        ),
    )
    exempt_reason: str | None = Field(
        default=None, description="Why the ref is exempt (required when 'exempt' is set)"
    )
    lead_pitch: StraightLeadPitch | None = None
    lead: LeadProfile | None = Field(
        default=None,
        description=(
            "Issue #10299: verified maximum lead dimensions for this part "
            "assignment, compared by assembly preflight against the finished "
            "plated hole of every matching reference's through-hole pads."
        ),
    )
    pad_leads: dict[str, LeadProfile] | None = Field(
        default=None,
        description=(
            "Issue #10299: per-pad-number lead overrides for packages with "
            "mixed leads, keyed by KiCad pad number (e.g. '2').  Takes "
            "precedence over ``lead`` for that pad number only."
        ),
    )
    land_pattern: SmdLandPattern | None = Field(
        default=None,
        description=(
            "Issue #10505: source-attributed manufacturer SMD land pattern for "
            "this exact BOM MPN, compared by assembly preflight against placed "
            "two-terminal SMD copper pads.  Issue #11021: numbered per-pad "
            "lands (and optional separate paste apertures) for multi-pad SMD parts."
        ),
    )
    mounting_holes: MountingHoleDeclaration | None = Field(
        default=None,
        description=(
            "Issue #10476: the package drawing's mounting-hole pattern for "
            "this part assignment.  Assembly preflight checks each matching "
            "reference's declared plated holes against it, independently of "
            "``lead``."
        ),
    )

    @field_validator("pad_leads", mode="before")
    @classmethod
    def normalize_pad_numbers(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        normalized = {}
        for key, profile in value.items():
            if type(key) is int:
                key = str(key)
            if not isinstance(key, str) or key in normalized:
                raise ValueError("pad numbers must be unique strings or integers")
            normalized[key] = profile
        return normalized

    @model_validator(mode="after")
    def _validate_exemption(self) -> BOMEntry:
        if self.exempt is None:
            if self.exempt_reason:
                raise ValueError(f"bom_entries '{self.ref}': exempt_reason set without exempt")
            return self
        if not (self.exempt_reason and self.exempt_reason.strip()):
            raise ValueError(
                f"bom_entries '{self.ref}': exempt='{self.exempt}' requires a non-empty exempt_reason"
            )
        if self.lcsc:
            raise ValueError(
                f"bom_entries '{self.ref}': an exempt entry must not set lcsc "
                f"(a part with an LCSC number is verified, not exempted)"
            )
        return self


class TerminalAssignment(SpecModel):
    """One terminal of a purchased part and where it wires to (Issue #10514).

    ``terminal`` is the project's own declaration of the part's terminal
    number, read by hand from the datasheet; nothing derives it from the part
    number. ``ref``, ``pad`` and ``net`` name the landing on the board and the
    net it is expected to carry, which ``kct export`` checks against the PCB. A
    terminal that is deliberately left unconnected sets ``unused`` and names no
    landing. A terminal wired to another purchased part or to a chassis point
    rather than to the board sets ``harness`` (Issue #11188); the project's
    ``harness`` wire list names it, and it names no landing either.
    """

    terminal: str = Field(
        ...,
        description="Terminal of the purchased part, numbered as its datasheet numbers it",
    )
    ref: str | None = Field(
        default=None, description="Board designator of the landing this terminal wires to"
    )
    pad: str | None = Field(default=None, description="Pad number of that landing")
    net: str | None = Field(
        default=None,
        description="Net the landing is expected to carry; compared with the PCB at export",
    )
    unused: bool = Field(
        default=False, description="True when the terminal is deliberately left unconnected"
    )
    harness: bool = Field(
        default=False,
        description="True when a harness wire, not a board landing, ends at this terminal",
    )

    @field_validator("terminal", "ref", "pad", "net", mode="before")
    @classmethod
    def _number_as_text(cls, value: Any) -> Any:
        """Keep a pad or terminal number written as a bare YAML integer as text."""
        if type(value) is int:
            return str(value)
        return value

    @field_validator("terminal", "ref", "pad", "net")
    @classmethod
    def _text_not_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError(f"{info.field_name} must be non-blank when set")
        return value

    @model_validator(mode="after")
    def _landing_or_unused(self) -> TerminalAssignment:
        landed = self.ref is not None or self.pad is not None or self.net is not None
        named = [label for label, on in (("unused", self.unused), ("harness", self.harness)) if on]
        if landed and named:
            raise ValueError(
                f"terminal '{self.terminal}' is both mapped to a landing and {named[0]}"
            )
        if len(named) > 1:
            raise ValueError(f"terminal '{self.terminal}' is both unused and wired by the harness")
        if not named and not (
            self.ref is not None and self.pad is not None and self.net is not None
        ):
            raise ValueError(
                f"terminal '{self.terminal}' needs ref, pad and net, unused: true or harness: true"
            )
        return self

    @property
    def landing(self) -> tuple[str, str, str] | None:
        """The ``(ref, pad, net)`` this terminal wires to; ``None`` for any other terminal."""
        if self.ref is None or self.pad is None or self.net is None:
            return None
        return self.ref, self.pad, self.net


class PurchasingEntry(SpecModel):
    """One supplementary procurement row: something to buy that is not placed (Issue #10431).

    Accessories and off-board parts a complete assembly needs but that have no
    KiCad placement of their own -- a fuse-holder cover, a cartridge bought
    separately, chassis resistors wired to land footprints. They never enter the
    fabricator BOM or CPL; the manufacturing export writes them beside those as a
    per-board purchasing list, which the submission handoff scales by the board
    quantity.

    A selected row may add ``terminals`` when the part wires to board landings
    and its terminal numbers differ from the pad numbers (Issue #10514). A row
    the project's ``harness`` wire list names (Issue #11188) carries a stable
    ``id`` for that purpose.
    """

    id: str | None = Field(
        default=None,
        description="Stable identifier a harness wire names this row by; omit when none does",
    )
    description: str = Field(..., description="What to buy")
    quantity: int = Field(
        ...,
        description="Units per board; already covers every linked designator",
    )
    refs: list[str] | None = Field(
        default=None,
        description="Board designators the item belongs to (wire lands included); omit for none",
    )
    manufacturer: str | None = Field(default=None, description="Manufacturer of the selected part")
    mpn: str | None = Field(
        default=None,
        description="Manufacturer Part Number of the selected part; quote it when it starts with a digit",
    )
    pending: str | None = Field(
        default=None,
        description="Set to what is still undecided instead of manufacturer/mpn: the part is not selected yet",
    )
    terminals: list[TerminalAssignment] | None = Field(
        default=None,
        description="Map of the selected part's terminals to board landings; omit for none",
    )

    @field_validator("description")
    @classmethod
    def _description_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("purchasing rows need a non-blank description")
        return value

    @field_validator("quantity", mode="before")
    @classmethod
    def _quantity_not_boolean(cls, value: Any) -> Any:
        if type(value) is bool:
            raise ValueError("quantity must be a positive whole number of units per board")
        return value

    @field_validator("quantity")
    @classmethod
    def _quantity_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("quantity must be a positive whole number of units per board")
        return value

    @field_validator("refs")
    @classmethod
    def _refs_not_blank(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        refs = []
        for ref in value:
            if not isinstance(ref, str) or not ref.strip():
                raise ValueError("refs must list non-blank designators")
            ref = ref.strip()
            if ref in refs:
                raise ValueError(f"refs must not repeat a designator: {ref}")
            refs.append(ref)
        return refs

    @field_validator("id", "manufacturer", "mpn", "pending")
    @classmethod
    def _optional_text_not_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError(f"{info.field_name} must be non-blank when set")
        return value

    @model_validator(mode="after")
    def _selection_is_complete(self) -> PurchasingEntry:
        if self.pending is not None:
            if self.manufacturer is not None or self.mpn is not None:
                raise ValueError("a pending row must not set manufacturer or mpn")
            return self
        if self.manufacturer is None or self.mpn is None:
            raise ValueError(
                "a selected row needs both manufacturer and mpn; "
                "otherwise pending must say what is still to be selected"
            )
        return self

    @field_validator("terminals")
    @classmethod
    def _terminals_distinct(
        cls, value: list[TerminalAssignment] | None
    ) -> list[TerminalAssignment] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("terminals must list at least one terminal of the part")
        seen: dict[str, str] = {}
        for assignment in value:
            if assignment.harness:
                landing = "harness"
            elif assignment.unused:
                landing = "unused"
            else:
                landing = f"{assignment.ref} pad {assignment.pad} ({assignment.net})"
            if assignment.terminal in seen:
                raise ValueError(
                    f"terminal '{assignment.terminal}' is declared more than once: "
                    f"{seen[assignment.terminal]} and {landing}"
                )
            seen[assignment.terminal] = landing
        return value

    @model_validator(mode="after")
    def _terminals_need_a_selected_part(self) -> PurchasingEntry:
        if self.pending is not None and self.terminals is not None:
            raise ValueError(
                "a pending row must not declare terminals: the part is not selected yet"
            )
        return self

    @model_validator(mode="after")
    def _terminal_landings_are_declared_refs(self) -> PurchasingEntry:
        """Keep a mapped landing within the designators the row declares (Issue #10582).

        A nonempty ``refs`` is the buyer's declaration of the designators the
        row belongs to, wire lands included, so a terminal wired to another
        footprint must have that footprint listed too. Without this a ``ref``
        typo that names a different real footprint passes the PCB check at
        export and is frozen under the wrong part. An omitted or empty ``refs``
        declares nothing to compare against and keeps its optional behaviour.
        """
        if not self.refs or not self.terminals:
            return self
        for assignment in self.terminals:
            landing = assignment.landing
            if landing is None or landing[0] in self.refs:
                continue
            raise ValueError(
                f"terminal '{assignment.terminal}' maps to {landing[0]}, which is not among "
                f"the row's declared refs ({', '.join(self.refs)}); correct the terminal's ref "
                f"or add {landing[0]} to refs"
            )
        return self


class ChassisEndpoint(SpecModel):
    """A named point on the chassis a harness wire ends at (Issue #11188)."""

    name: str = Field(..., description="Name a harness wire's end refers to")
    description: str | None = Field(
        default=None, description="Where on the chassis the point is, for the assembler"
    )

    @field_validator("name", "description")
    @classmethod
    def _text_not_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError(f"{info.field_name} must be non-blank when set")
        return value


class HarnessNode(SpecModel):
    """One point a harness wire or an ordered series path names (Issue #11188).

    Exactly one of: a copper pad on the board being exported (``ref`` and
    ``pad``), a purchased part (``item``, the stable ``id`` of a purchasing row)
    or a declared chassis point (``chassis``). Nothing is inferred: a wire end
    on the board declares its ``net`` and one on a purchased part its
    ``terminal`` (:class:`HarnessEndpoint`); a series path point names the place
    alone.
    """

    ref: str | None = Field(
        default=None, description="Board designator of a copper pad on the board being exported"
    )
    pad: str | None = Field(default=None, description="Pad number of that landing")
    item: str | None = Field(
        default=None, description="Stable id of the purchased part, as its purchasing row declares"
    )
    chassis: str | None = Field(
        default=None, description="Name of a declared chassis point (harness.chassis)"
    )

    @field_validator("ref", "pad", "item", "chassis", mode="before")
    @classmethod
    def _number_as_text(cls, value: Any) -> Any:
        """Keep a pad number written as a bare YAML integer as text."""
        if type(value) is int:
            return str(value)
        return value

    @field_validator("ref", "pad", "item", "chassis")
    @classmethod
    def _text_not_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError(f"{info.field_name} must be non-blank when set")
        return value

    @model_validator(mode="after")
    def _one_kind(self) -> HarnessNode:
        kinds = [
            label
            for label, named in (
                ("a board landing (ref and pad)", self.ref is not None or self.pad is not None),
                ("a purchased part (item)", self.item is not None),
                ("a chassis point (chassis)", self.chassis is not None),
            )
            if named
        ]
        if len(kinds) != 1:
            raise ValueError(
                "a harness point names exactly one of a board landing (ref and pad), "
                "a purchased part (item) or a chassis point (chassis); this names "
                + ("none of them" if not kinds else " and ".join(kinds))
            )
        if (self.ref is None) != (self.pad is None):
            raise ValueError("a harness point on the board names both ref and pad")
        details = sorted(key for key in ("net", "terminal") if key in (self.model_extra or {}))
        if details:
            raise ValueError(
                f"a harness point carries no {', '.join(details)}; "
                "those belong on a wire end (harness.wires)"
            )
        return self


class HarnessEndpoint(HarnessNode):
    """One end of a harness wire: a point plus what the wire establishes there (Issue #11188)."""

    net: str | None = Field(
        default=None,
        description="Net the board landing is expected to carry; compared with the PCB at export",
    )
    terminal: str | None = Field(
        default=None,
        description="Terminal of the purchased part, as its row declares it for the harness",
    )

    @field_validator("net", "terminal", mode="before")
    @classmethod
    def _detail_as_text(cls, value: Any) -> Any:
        if type(value) is int:
            return str(value)
        return value

    @field_validator("net", "terminal")
    @classmethod
    def _detail_not_blank(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError(f"{info.field_name} must be non-blank when set")
        return value

    @model_validator(mode="after")
    def _detail_matches_point(self) -> HarnessEndpoint:
        if self.ref is not None and self.net is None:
            raise ValueError("a wire end on the board names its net")
        if self.item is not None and self.terminal is None:
            raise ValueError("a wire end on a purchased part names its terminal")
        if self.ref is None and self.net is not None:
            raise ValueError("net belongs on a wire end that names ref and pad")
        if self.item is None and self.terminal is not None:
            raise ValueError("terminal belongs on a wire end that names item")
        return self


class HarnessWire(SpecModel):
    """One point-to-point wire of the harness (Issue #11188)."""

    ends: list[HarnessEndpoint] = Field(
        ...,
        min_length=2,
        max_length=2,
        description="The two ends of the wire, each naming one harness point",
    )


class SeriesPath(SpecModel):
    """An ordered path the wires must establish through harness points in turn (Issue #11188).

    Consecutive points must be joined by a wire; a purchased part in the middle
    of the path must be entered and left at different terminals; and no wire may
    join two of the path's points that are not consecutive, which would bypass
    what lies between them.
    """

    name: str = Field(
        ..., description="The requirement this path establishes; its diagnostics name it"
    )
    path: list[HarnessNode] = Field(
        ..., min_length=2, description="The points in the order the current takes them"
    )

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("a series path needs a non-blank name")
        return value

    @field_validator("path")
    @classmethod
    def _points_distinct(cls, value: list[HarnessNode]) -> list[HarnessNode]:
        seen: list[HarnessNode] = []
        for point in value:
            for earlier in seen:
                if earlier == point:
                    raise ValueError(f"series path names {_describe_node(earlier)} twice")
            seen.append(point)
        return value


class HarnessSpec(SpecModel):
    """The project's opt-in point-to-point wire list between purchased parts (Issue #11188).

    The terminal map of a purchasing row can only land a terminal on the board
    or leave it unused. A wire whose both ends are populated off the board --
    a thermal cutout's tab to a chassis resistor's lug -- is declared here
    instead: every purchased end names a row by its stable ``id`` and one of
    the terminals that row declares with ``harness: true``. ``kct export``
    checks each end against the purchasing rows and each board end against the
    PCB, validates the ordered ``series`` paths, and writes the list beside
    ``purchasing.json``.
    """

    chassis: list[ChassisEndpoint] | None = Field(
        default=None, description="Named points on the chassis a wire may end at"
    )
    wires: list[HarnessWire] = Field(..., description="One entry per wire, each with two ends")
    series: list[SeriesPath] | None = Field(
        default=None, description="Ordered paths the wires must establish"
    )

    @field_validator("wires")
    @classmethod
    def _wires_present(cls, value: list[HarnessWire]) -> list[HarnessWire]:
        if not value:
            raise ValueError("harness wires must list at least one wire")
        return value

    @field_validator("chassis")
    @classmethod
    def _chassis_distinct(cls, value: list[ChassisEndpoint] | None) -> list[ChassisEndpoint] | None:
        if value is None:
            return None
        seen: set[str] = set()
        for point in value:
            if point.name in seen:
                raise ValueError(f"chassis points must not repeat a name: {point.name}")
            seen.add(point.name)
        return value

    @field_validator("series")
    @classmethod
    def _series_distinct(cls, value: list[SeriesPath] | None) -> list[SeriesPath] | None:
        if value is None:
            return None
        seen: set[str] = set()
        for path in value:
            if path.name in seen:
                raise ValueError(f"series paths must not repeat a name: {path.name}")
            seen.add(path.name)
        return value


def _describe_node(node: HarnessNode) -> str:
    """Name a harness point the way its author wrote it, for diagnostics."""
    if node.ref is not None:
        return f"{node.ref} pad {node.pad}"
    if node.item is not None:
        return f"item '{node.item}'"
    return f"chassis point '{node.chassis}'"


class Suggestions(SpecModel):
    """Design suggestions and preferences (SHOULD, not MUST)."""

    components: dict[str, ComponentSuggestion] | None = Field(
        default=None, description="Component suggestions by function"
    )
    layout: list[str] | None = Field(default=None, description="Layout suggestions")
    bom: BOMSuggestions | None = Field(default=None, description="BOM suggestions")
    notes: list[str] | None = Field(default=None, description="General design notes")


class Decision(SpecModel):
    """Design decision with rationale."""

    topic: str = Field(..., description="Decision topic")
    choice: str = Field(..., description="Chosen option")
    rationale: str = Field(..., description="Reasoning for the decision")
    date: datetime.date | None = Field(default=None, description="Decision date")
    phase: DesignPhase | str | None = Field(
        default=None, description="Design phase when decision was made"
    )
    alternatives: list[str] | None = Field(
        default=None, description="Alternative options considered"
    )
    author: str | None = Field(default=None, description="Who made the decision")


class PhaseProgress(SpecModel):
    """Progress tracking for a single phase."""

    status: PhaseStatus = Field(default=PhaseStatus.PENDING, description="Phase status")
    started: datetime.date | None = Field(default=None, description="Start date")
    completed: datetime.date | None = Field(default=None, description="Completion date")
    checklist: list[str] | None = Field(
        default=None, description="Checklist items with [x] or [ ] prefix"
    )
    notes: str | None = Field(default=None, description="Phase notes")


class Progress(SpecModel):
    """Overall project progress tracking."""

    phase: DesignPhase | str = Field(
        default=DesignPhase.CONCEPT, description="Current design phase"
    )
    phases: dict[str, PhaseProgress] | None = Field(default=None, description="Progress by phase")
    blockers: list[str] | None = Field(default=None, description="Current blockers")


class ValidationResult(SpecModel):
    """Single validation result."""

    status: str = Field(..., description="pass, fail, warning, pending")
    errors: int = Field(default=0, description="Error count")
    warnings: int = Field(default=0, description="Warning count")
    details: list[str] | None = Field(default=None, description="Detailed messages")


class Validation(SpecModel):
    """Validation results from design tools."""

    last_run: datetime.datetime | None = Field(
        default=None, description="Last validation timestamp"
    )
    schematic: dict[str, ValidationResult] | None = Field(
        default=None, description="Schematic validation (ERC, etc.)"
    )
    layout: dict[str, ValidationResult] | None = Field(
        default=None, description="Layout validation (DRC, etc.)"
    )
    bom: dict[str, ValidationResult] | None = Field(
        default=None, description="BOM validation (availability, etc.)"
    )


class ProjectSpec(SpecModel):
    """Complete project specification (.kct file)."""

    kct_version: str = Field(default="1.0", description="KCT format version")
    project: ProjectMetadata = Field(..., description="Project metadata")
    build: BuildConfig | None = Field(
        default=None, description="Build-pipeline configuration (route recipe, etc.)"
    )
    intent: DesignIntent | None = Field(default=None, description="Design intent")
    requirements: Requirements | None = Field(default=None, description="Requirements")
    suggestions: Suggestions | None = Field(default=None, description="Suggestions")
    bom_entries: list[BOMEntry] | None = Field(
        default=None,
        description="Per-reference BOM part mappings (MPN, LCSC)",
    )
    purchasing: list[PurchasingEntry] | None = Field(
        default=None,
        description="Supplementary per-board procurement rows for accessories and off-board parts",
    )
    harness: HarnessSpec | None = Field(
        default=None,
        description=(
            "Issue #11188: opt-in point-to-point wire list between purchased parts, "
            "chassis points and verified board landings, with ordered series paths."
        ),
    )
    decisions: list[Decision] | None = Field(default=None, description="Design decisions")
    wire_terminations: list[WireTermination] | None = Field(
        default=None,
        description=(
            "Issue #10473: wire or ferrule landings that assembly preflight "
            "assesses without a bom_entries part assignment, one per pad."
        ),
    )
    no_lead_pads: list[NoLeadPad] | None = Field(
        default=None,
        description=(
            "Issue #10812: plated through-hole pads declared to have no inserted "
            "component lead or wire (e.g. bare probe-only test points), with an "
            "auditable source."
        ),
    )
    firmware: FirmwareDeclarations | None = Field(
        default=None,
        description=(
            "Issue #11159: pin expectations of each named firmware target, checked "
            "against the schematic and the board by `kct validate --firmware-target`."
        ),
    )
    progress: Progress | None = Field(default=None, description="Progress tracking")
    validation: Validation | None = Field(default=None, description="Validation results")

    @field_validator("kct_version")
    @classmethod
    def validate_version(cls, v: str) -> str:
        """Validate KCT format version."""
        supported = ["1.0"]
        if v not in supported:
            raise ValueError(f"Unsupported kct_version: {v}. Supported: {supported}")
        return v

    def get_completion_percentage(self) -> float:
        """Calculate overall completion percentage based on checklists."""
        if not self.progress or not self.progress.phases:
            return 0.0

        total_items = 0
        completed_items = 0

        for phase in self.progress.phases.values():
            if phase.checklist:
                for item in phase.checklist:
                    total_items += 1
                    if item.startswith("[x]") or item.startswith("[X]"):
                        completed_items += 1

        return (completed_items / total_items * 100) if total_items > 0 else 0.0

    def get_current_phase_progress(self) -> PhaseProgress | None:
        """Get progress for the current phase."""
        if not self.progress or not self.progress.phases:
            return None
        phase_key = (
            self.progress.phase.value
            if isinstance(self.progress.phase, DesignPhase)
            else self.progress.phase
        )
        return self.progress.phases.get(phase_key)
