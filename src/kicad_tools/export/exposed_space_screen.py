"""Exposed-face copper spacing at a sourced conductor tolerance (Issues #10995, #11008).

Native DRC measures the nominal artwork, so a gap that a fabrication
tolerance takes below the project's finished-spacing target passes it and is
missed. The opt-in screen measures the Gerber copper the package will ship --
not the board file -- and appends one
:class:`~kicad_tools.export.preflight.PreflightResult` named
``exposed_space_screen``. A standard export does not run it. Two models of
the finished gap exist and exactly one is given per screen.

Percentage reduction (#10995)
    A fabricator that publishes a percentage reduction in *conductor space*
    states a model distinct from a track-width tolerance: the finished gap
    between two conductors is ``nominal_gap * (1 - reduction)``, and it
    applies to every different-net pair on an exposed face, pad-to-trace and
    pad-to-pad included. A 2.53702 mm gap that a 30 % reduction takes to
    1.77591 mm passes a 2.50 mm project target. ``kct export
    --exposed-space-reduction PCT --exposed-space-reduction-source TEXT``.

Absolute edge allowance (#11008)
    A fabricator's site matrix that labels an *etch tolerance* is read the way
    the user says it is, never inferred from the label:
    ``--exposed-space-edge-allowance MM`` is positive and finite (zero is
    refused, as #10995 refuses a zero percentage);
    ``--exposed-space-edge-interpretation`` is ``per_edge`` -- each of the two
    opposing copper edges moves inward by ``MM``, ``bound = gap - 2 * MM`` --
    or ``whole_gap`` -- ``bound = gap - MM`` -- with no default; and
    ``--exposed-space-edge-source TEXT`` cites the matrix. On the issue's
    fixture a 2.536152 mm pad-to-track gap at 0.0254 mm per edge finishes at
    2.485352 mm, 0.014648 mm below a 2.50 mm target.

The two are mutually exclusive: both supplied, or either partially supplied,
is an error, never a default (:func:`opt_in_spec`).

Targets
    Each named net pair is held to the larger of its two nets' resolved
    net-class clearances -- the board's native ``.kicad_pro`` classes, read
    with KiCad's priority and inheritance semantics -- and of an explicit
    ``--exposed-space-target MM --exposed-space-target-source TEXT``, which is
    a floor every pair is held to and is required for the percentage model
    (as in #10995). Every finding records its target and what supplied it. A
    net that resolves to no class while classes are in use makes coverage
    ``incomplete``: no clearance is substituted for it.

What is measured
    Every plotted object of the face's copper member, with the X2 object
    attributes active when it was drawn: traces (draws), pad and via flashes,
    and regions. For every pair of copper of *different* nets whose bound
    falls below the pair's target, a finding reports the nominal edge-to-edge
    gap, the allowance taken off it, the finished bound, the signed margin to
    the target, the face and layer, the net pair, the closest points of the
    two boundaries, the object kinds, and the tolerance and the target with
    their sources.

    A same-net pair is excluded: copper of one named net is not spaced against
    itself. Copper plotted with an empty net (a plotted "no net") has no net
    to share, so it is measured against every neighbour. A zero gap is a
    tangent (``overlap_mm2`` zero) or an overlap (``overlap_mm2`` positive);
    both are findings.

Coverage
    ``coverage.status`` is ``complete`` only when both faces' copper members
    were read, no copper without an X2 net attribute lies within the reach
    of another object, and no named net of a measured pair resolves to no
    class while classes are in use. Otherwise it is ``incomplete`` and
    ``coverage.reasons`` names ``<Layer>:missing_artwork`` (member absent,
    ambiguous, unreadable, or not the layer its name claims),
    ``<Layer>:unattributed_copper`` (copper whose net is unknown lies close
    enough to be of another net and hide a finding) or
    ``<Layer>:unresolved_class`` (a named net has no class clearance, so a
    pair may be judged against too small a target or not at all). A face that
    plots a named net but too few objects for a pair is held to the same rule:
    with no target to judge against, it is ``incomplete`` too (#11064).
    Findings on measured faces are kept either way, and a zero is only a
    measured zero under complete coverage.

Separation
    The bound is a project routing target. It is not creepage, insulation
    certification or order acceptance, and no voltage-based threshold is
    applied. The supplier's submitted-artwork minimum (``min_artwork_gap_mm``
    of ``kct finished-width``) and the track-width tolerance models (#10809,
    #10917) are separate inputs: neither is read here, and no tolerance is
    stacked on geometry another model already widened. Conductor-width
    tolerance and fixed-centreline models, edge-to-board, mask-to-copper,
    cross-layer and slot or drill checks have their own models.

Record
    ``PreflightResult.data`` is the versioned dictionary below, serialized
    as-is by ``kct export --format json`` and by ``manifest.json``::

        {
          "schema_version": 2,
          "archive": "gerbers/gerbers.zip",
          "archive_sha256": "...",
          "coordinate_frame": "sheet-absolute, y down, mm",
          "plot_origin_mm": [100.0, 50.0],
          "model": {
            "space_reduction_pct": 30.0, "reduction_factor": 0.7, "reduction_source": "...",
            "edge_allowance_mm": null, "edge_allowance_interpretation": null,
            "edge_allowance_source": null, "opposing_edges": null, "gap_reduction_mm": null,
            "target_mm": 2.5, "target_source": "project routing class", "reach_mm": 3.571429,
            "tolerance": "a 30% conductor-space reduction",
            "bound": "nominal_gap_mm * reduction_factor; a finding when bound_mm < target_mm",
            "scope": "...", "same_net": "excluded ...", "separate_inputs": "..."
          },
          "targets": {
            "net_classes": {"VCC": {"clearance_mm": 2.5, "source_class": "HV"}},
            "problem": null
          },
          "faces": {
            "F": {"layer": "F.Cu", "member": "board-F_Cu.gtl", "sha256": "...",
                  "status": "complete", "reasons": [], "detail": null,
                  "features": 12, "attributed": 12, "unattributed": 0,
                  "unattributed_in_reach": 0, "unresolved_in_reach": 0,
                  "reach_mm": 3.571429, "candidate_pairs": 3, "findings": 1},
            "B": {"...": "..."}
          },
          "findings": [
            {"face": "F", "layer": "F.Cu", "net_a": "GND", "net_b": "VCC",
              "a": {"kind": "pad", "net": "GND", "component": "U1", "pad": "3", "index": 2},
              "b": {"kind": "trace", "net": "VCC", "component": null, "pad": null, "index": 5},
              "nominal_gap_mm": 2.53702,
              "allowance_mm": 0.761106, "allowance_interpretation": "proportional",
              "space_reduction_pct": 30.0, "reduction_source": "...",
              "edge_allowance_mm": null, "edge_allowance_interpretation": null,
              "edge_allowance_source": null,
              "bound_mm": 1.775914,
              "target_mm": 2.5, "target_source": "project routing class",
              "target_class": null, "target_net": null,
              "margin_mm": -0.724086,
              "overlap_mm2": 0.0, "closest_points_mm": [[110.0, 60.5], [110.0, 63.03702]]}
          ],
          "summary": {"findings": 1, "by_face": {"F": 1, "B": 0}},
          "coverage": {"status": "complete", "reasons": []}
        }

    ``model.target_mm`` / ``model.target_source`` are the explicit floor;
    ``targets.net_classes`` is each plotted net's resolved class clearance and
    the class that supplied it; ``targets.problem`` says why the project's
    classes could not be read. A face's ``reach_mm`` is the nominal gap whose
    bound equals the largest target any of its pairs can have, ``null`` when
    the face has no target to judge against. ``margin_mm`` is ``bound_mm -
    target_mm``: negative is below. ``closest_points_mm`` are in the board's
    sheet frame: the plot frame of the copper member shifted by
    ``plot_origin_mm``, which the export takes from its Gerber configuration.
    The gaps themselves do not depend on it. The status is ``OK`` only with
    complete coverage and no finding, ``WARN`` otherwise, and never ``FAIL``:
    a routing target does not block an export.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import numpy as np
import shapely  # type: ignore[import-untyped]
from shapely import STRtree
from shapely.ops import nearest_points  # type: ignore[import-untyped]

from ..validate.gerber_geometry import GerberFeature, parse_gerber_geometry
from .preflight import PreflightResult

if TYPE_CHECKING:
    from ..core.project_clearance import NetclassClearance

CHECK_NAME = "exposed_space_screen"
SCHEMA_VERSION = 2
ROUTING_TARGET = (
    "a project routing target, not creepage, insulation certification or order acceptance"
)
SCOPE = (
    "exposed-face copper spacing of the shipped Gerber archive at a sourced "
    f"conductor tolerance; {ROUTING_TARGET}: a layout target, not an insulation verdict"
)
SAME_NET = (
    "excluded: copper of one named net is not spaced against itself; copper plotted "
    "with no net is measured against every neighbour"
)
SEPARATE_INPUTS = (
    "the supplier's submitted-artwork minimum (kct finished-width min_artwork_gap_mm) and "
    "track-width tolerances are separate inputs, not read here; edge, mask, cross-layer and "
    "slot checks have their own models"
)
TARGET_RULE = (
    "each named net pair is held to the larger of its two nets' resolved net-class "
    "clearances, floored by the explicit target when one is given; the explicit target "
    "supplies the target on a tie"
)

#: The exposed copper layers, in the order they are reported.
LAYERS = ("F.Cu", "B.Cu")
FACE_OF = {"F.Cu": "F", "B.Cu": "B"}
_MEMBER_SUFFIX = {"F.Cu": "F_Cu", "B.Cu": "B_Cu"}
#: ``%TF.FileFunction`` of each layer as KiCad writes it: ``(kind, side)``.
_FILE_FUNCTION = {"F.Cu": ("Copper", "Top"), "B.Cu": ("Copper", "Bot")}
_MEMBER_RE = {
    layer: re.compile(rf"-{suffix}\.[A-Za-z0-9]+$") for layer, suffix in _MEMBER_SUFFIX.items()
}
_FILE_FUNCTION_RE = re.compile(r"%TF\.FileFunction,([^*\s]+)\*%")
_PLOT_SUFFIX_RE = re.compile(r"\.(g[a-z0-9]{1,3}|drl)$", re.IGNORECASE)

COMPLETE = "complete"
INCOMPLETE = "incomplete"
MISSING_ARTWORK = "missing_artwork"
UNATTRIBUTED_COPPER = "unattributed_copper"
UNRESOLVED_CLASS = "unresolved_class"

#: What an absolute allowance displaces. ``per_edge`` moves each of the two
#: opposing copper edges inward; ``whole_gap`` comes off the gap as a whole.
PER_EDGE = "per_edge"
WHOLE_GAP = "whole_gap"
INTERPRETATIONS = (PER_EDGE, WHOLE_GAP)
#: How many opposing copper edges each interpretation moves inward.
_EDGES = {PER_EDGE: 2, WHOLE_GAP: 1}
#: A percentage reduction is proportional to the gap it comes off.
PROPORTIONAL = "proportional"

#: A plotted "no net" (``%TO.N,*%``), as distinct from no net attribute at all.
NO_NET = ""
#: A gap this small is edge contact or overlap, so the overlap area is taken.
_CONTACT_MM = 1e-9
#: The tree query is padded by this so a pair exactly at the reach is still
#: measured exactly instead of dropped by the query's own rounding.
_QUERY_SLACK_MM = 1e-6
_DETAIL_ROWS = 20

_FIELDS = ("space_reduction_pct", "target_mm", "space_reduction_source", "space_target_source")
_EDGE_FIELDS = ("edge_allowance_mm", "edge_allowance_interpretation", "edge_allowance_source")


def _finite(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _source(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must name where the figure comes from, got {value!r}")
    return value.strip()


def _positive(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be positive, got {value!r}")
    return number


# --------------------------------------------------------------------------- the tolerance


@dataclass(frozen=True)
class SpaceReduction:
    """A sourced conductor-space reduction and the finished gap it is judged against.

    ``reduction_pct`` is strictly between 0 and 100: zero is no reduction and
    100 a vanishing gap, and neither is a tolerance. ``target_mm`` is positive
    and finite, and is the explicit floor every pair is held to. Both sources
    are non-empty, which is what makes the figures sourced rather than
    assumed. Any other input raises ``ValueError``, so an invalid
    specification never runs with a default.
    """

    reduction_pct: float
    target_mm: float
    reduction_source: str
    target_source: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "reduction_pct", _finite(self.reduction_pct, "space_reduction_pct")
        )
        object.__setattr__(self, "target_mm", _positive(self.target_mm, "target_mm"))
        if not 0.0 < self.reduction_pct < 100.0:
            raise ValueError(
                f"space_reduction_pct must be strictly between 0 and 100, got {self.reduction_pct!r}"
            )
        object.__setattr__(
            self, "reduction_source", _source(self.reduction_source, "space_reduction_source")
        )
        object.__setattr__(
            self, "target_source", _source(self.target_source, "space_target_source")
        )

    @classmethod
    def opt_in(
        cls,
        reduction_pct: float | None,
        target_mm: float | None,
        reduction_source: str | None,
        target_source: str | None,
    ) -> SpaceReduction | None:
        """The specification when every input was supplied, ``None`` when none was.

        Raises ``ValueError`` when only some were: the screen has no defaults,
        so a partial specification fails closed rather than running on a guess.
        """
        values = (reduction_pct, target_mm, reduction_source, target_source)
        if all(value is None for value in values):
            return None
        missing = [name for name, value in zip(_FIELDS, values, strict=True) if value is None]
        if missing:
            raise ValueError(
                "the exposed space screen needs space_reduction_pct, target_mm, "
                "space_reduction_source and space_target_source together; missing "
                + ", ".join(missing)
            )
        return cls(reduction_pct, target_mm, reduction_source, target_source)  # type: ignore[arg-type]

    @property
    def fraction(self) -> float:
        """The reduction as a fraction of the nominal gap."""
        return self.reduction_pct / 100.0

    @property
    def factor(self) -> float:
        """What remains of a nominal gap after the reduction."""
        return 1.0 - self.fraction

    @property
    def reach_mm(self) -> float:
        """The nominal gap whose bound equals the target; nothing farther is a finding."""
        return self.reach_for(self.target_mm)

    def reach_for(self, target_mm: float) -> float:
        """The nominal gap whose reduced bound equals ``target_mm``."""
        return target_mm / self.factor

    @property
    def tolerance_text(self) -> str:
        return f"a {self.reduction_pct:g}% conductor-space reduction"

    def bound_mm(self, gap_mm: float) -> float:
        """The finished gap a nominal ``gap_mm`` is reduced to."""
        return gap_mm * self.factor

    def allowance_fields(self, gap_mm: float) -> dict[str, Any]:
        return {
            "space_reduction_pct": self.reduction_pct,
            "reduction_source": self.reduction_source,
            "edge_allowance_mm": None,
            "edge_allowance_interpretation": None,
            "edge_allowance_source": None,
            "allowance_mm": round(gap_mm - self.bound_mm(gap_mm), 6),
            "allowance_interpretation": PROPORTIONAL,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_reduction_pct": self.reduction_pct,
            "reduction_factor": self.factor,
            "reduction_source": self.reduction_source,
            "edge_allowance_mm": None,
            "edge_allowance_interpretation": None,
            "edge_allowance_source": None,
            "opposing_edges": None,
            "gap_reduction_mm": None,
            "target_mm": self.target_mm,
            "reach_mm": round(self.reach_mm, 6),
            "target_source": self.target_source,
            "tolerance": self.tolerance_text,
            "bound": "nominal_gap_mm * reduction_factor; a finding when bound_mm < target_mm",
            "scope": SCOPE,
            "same_net": SAME_NET,
            "separate_inputs": SEPARATE_INPUTS,
        }


@dataclass(frozen=True)
class EdgeAllowance:
    """A sourced absolute etch allowance on the finished gap, in millimetres.

    ``allowance_mm`` is positive and finite: zero is no allowance, and like
    #10995's strict ``0 < pct`` it is refused rather than run as a nominal
    control. ``interpretation`` states what the figure displaces and has no
    default: ``per_edge`` moves each of the two opposing copper edges inward
    by the allowance (``bound = gap - 2 * allowance``), ``whole_gap`` takes it
    off the gap as a whole (``bound = gap - allowance``). The supplier's label
    is never inferred from: the user states the interpretation and cites
    ``allowance_source``.

    ``target_mm`` / ``target_source`` are an optional explicit floor. Without
    them each pair is judged against its nets' net-class clearances alone; one
    without the other is refused. A negative bound is an overlap the allowance
    has deepened.
    """

    allowance_mm: float
    interpretation: str
    allowance_source: str
    target_mm: float | None = None
    target_source: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowance_mm", _positive(self.allowance_mm, "edge_allowance_mm"))
        if self.interpretation not in INTERPRETATIONS:
            raise ValueError(
                "edge_allowance_interpretation must be per_edge or whole_gap, got "
                f"{self.interpretation!r}"
            )
        object.__setattr__(
            self, "allowance_source", _source(self.allowance_source, "edge_allowance_source")
        )
        if (self.target_mm is None) != (self.target_source is None):
            raise ValueError(
                "the exposed space screen needs target_mm and space_target_source together, "
                "or neither"
            )
        if self.target_mm is not None:
            object.__setattr__(self, "target_mm", _positive(self.target_mm, "target_mm"))
            object.__setattr__(
                self, "target_source", _source(self.target_source, "space_target_source")
            )

    @property
    def edges(self) -> int:
        """How many opposing copper edges the allowance moves inward."""
        return _EDGES[self.interpretation]

    @property
    def gap_reduction_mm(self) -> float:
        """What the allowance takes off every gap, whatever its size."""
        return self.edges * self.allowance_mm

    @property
    def tolerance_text(self) -> str:
        return f"a {self.allowance_mm:g} mm {self.interpretation.replace('_', '-')} allowance"

    def reach_for(self, target_mm: float) -> float:
        """The nominal gap whose finished bound equals ``target_mm``."""
        return target_mm + self.gap_reduction_mm

    def bound_mm(self, gap_mm: float) -> float:
        """The finished gap a nominal ``gap_mm`` is reduced to."""
        return gap_mm - self.gap_reduction_mm

    def allowance_fields(self, gap_mm: float) -> dict[str, Any]:
        return {
            "space_reduction_pct": None,
            "reduction_source": None,
            "edge_allowance_mm": self.allowance_mm,
            "edge_allowance_interpretation": self.interpretation,
            "edge_allowance_source": self.allowance_source,
            "allowance_mm": round(self.gap_reduction_mm, 6),
            "allowance_interpretation": self.interpretation,
        }

    def to_dict(self) -> dict[str, Any]:
        target = self.target_mm
        return {
            "space_reduction_pct": None,
            "reduction_factor": None,
            "reduction_source": None,
            "edge_allowance_mm": self.allowance_mm,
            "edge_allowance_interpretation": self.interpretation,
            "edge_allowance_source": self.allowance_source,
            "opposing_edges": self.edges,
            "gap_reduction_mm": self.gap_reduction_mm,
            "target_mm": target,
            "reach_mm": None if target is None else round(self.reach_for(target), 6),
            "target_source": self.target_source,
            "tolerance": self.tolerance_text,
            "bound": (
                f"nominal_gap_mm - {self.edges} * edge_allowance_mm ({self.interpretation}); "
                "a finding when bound_mm < target_mm"
            ),
            "scope": SCOPE,
            "same_net": SAME_NET,
            "separate_inputs": SEPARATE_INPUTS,
        }


#: Either tolerance model; a screen takes exactly one.
Tolerance = SpaceReduction | EdgeAllowance


def opt_in_spec(
    reduction_pct: float | None,
    target_mm: float | None,
    reduction_source: str | None,
    target_source: str | None,
    edge_allowance_mm: float | None = None,
    edge_allowance_interpretation: str | None = None,
    edge_allowance_source: str | None = None,
) -> Tolerance | None:
    """The specification when one tolerance model was supplied in full, ``None`` when none was.

    The percentage reduction (#10995) and the absolute edge allowance (Issue
    #11008) are two models of the same finished gap and are never combined:
    both supplied together is an error, and either one partially supplied is
    an error naming what is missing. ``target_mm`` / ``target_source`` are the
    explicit floor, required for the percentage model and optional for the
    absolute one. The screen has no defaults, so a partial specification fails
    closed rather than running on a guess.
    """
    edge = (edge_allowance_mm, edge_allowance_interpretation, edge_allowance_source)
    if all(value is None for value in edge):
        return SpaceReduction.opt_in(reduction_pct, target_mm, reduction_source, target_source)
    if reduction_pct is not None or reduction_source is not None:
        raise ValueError(
            "the exposed space screen takes a percentage conductor-space reduction "
            "(space_reduction_pct) or an absolute edge allowance (edge_allowance_mm), "
            "never both; drop one"
        )
    missing = [name for name, value in zip(_EDGE_FIELDS, edge, strict=True) if value is None]
    if missing:
        raise ValueError(
            "the exposed space screen needs edge_allowance_mm, edge_allowance_interpretation "
            "and edge_allowance_source together; missing " + ", ".join(missing)
        )
    return EdgeAllowance(
        cast(float, edge_allowance_mm),
        cast(str, edge_allowance_interpretation),
        cast(str, edge_allowance_source),
        target_mm,
        target_source,
    )


# --------------------------------------------------------------------------- net-class targets


@dataclass(frozen=True)
class PairTarget:
    """What one net pair's finished gap is held to, and what supplied it."""

    mm: float
    source: str
    source_class: str | None = None
    net: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_mm": self.mm,
            "target_source": self.source,
            "target_class": self.source_class,
            "target_net": self.net,
        }


@dataclass(frozen=True)
class _Classes:
    """Each plotted net's resolved class clearance, and why the project could not be read."""

    targets: Mapping[str, NetclassClearance]
    problem: str | None = None

    @property
    def in_use(self) -> bool:
        """Whether the board's classes were asked to judge the pairs, resolved or not."""
        return bool(self.targets) or self.problem is not None


_NO_CLASSES = _Classes({})


def class_targets_for(
    project: Mapping[str, Any] | Path | str | None, net_names: Iterable[str]
) -> _Classes:
    """Resolve each plotted net's net-class clearance from the board's ``.kicad_pro``.

    ``project`` is the project's data, the path of the ``.kicad_pro`` beside
    the board, or ``None``. The classes are read with KiCad's priority and
    inheritance semantics by
    :func:`~kicad_tools.core.project_clearance.resolve_project_clearances`
    (``resolve_net_class_map_for_board`` only rekeys a sidecar map and is not
    consulted). No file means no classes, as in #10995. A file that cannot be
    read, or classes that cannot be resolved, resolve nothing and say why: no
    clearance is ever substituted, so a pair is then judged only against the
    explicit target and the coverage says so.
    """
    if project is None:
        return _NO_CLASSES
    name = "project"
    try:
        data: Any = project
        if isinstance(project, (str, Path)):
            name = Path(project).name
            from ..core.project_file import load_project

            data = load_project(project)
        from ..core.project_clearance import resolve_project_clearances

        return _Classes(dict(resolve_project_clearances(data, list(net_names))))
    except FileNotFoundError:
        return _NO_CLASSES
    except (OSError, ValueError) as exc:
        return _Classes({}, f"{name} net classes not resolved: {exc}")


def _pair_target(
    spec: Tolerance,
    class_targets: Mapping[str, NetclassClearance],
    net_a: str | None,
    net_b: str | None,
) -> PairTarget | None:
    """The pair's target: the explicit floor, raised by either net's class clearance."""
    best = None
    if spec.target_mm is not None and spec.target_source is not None:
        best = PairTarget(spec.target_mm, spec.target_source)
    for net in (net_a, net_b):
        cls = class_targets.get(net) if net is not None else None
        if cls is not None and (best is None or cls.clearance > best.mm):
            best = PairTarget(
                cls.clearance, f"net class {cls.source_class} (net {net})", cls.source_class, net
            )
    return best


def _face_reach(
    spec: Tolerance, class_targets: Mapping[str, NetclassClearance], nets: np.ndarray
) -> float | None:
    """The reach of the largest target any pair on a face can have, or ``None`` when there is none."""
    largest = spec.target_mm
    for net in set(nets):
        cls = class_targets.get(net) if net is not None else None
        if cls is not None and (largest is None or cls.clearance > largest):
            largest = cls.clearance
    return None if largest is None else spec.reach_for(largest)


# --------------------------------------------------------------------------- archive members


@dataclass
class _Copper:
    """One exposed copper member of the archive, read into features."""

    layer: str
    member: str | None = None
    sha256: str | None = None
    features: tuple[GerberFeature, ...] = ()
    problem: str | None = None
    #: Half the member's coordinate step, mm: the uncertainty of every plotted
    #: coordinate (Issue #11453).
    resolution_mm: float = 0.0


def _member_name(name: str) -> str:
    """The file name inside a member path, with any directory removed."""
    return name.replace("\\", "/").rsplit("/", 1)[-1]


def _claim(name: str, text: str) -> tuple[frozenset[str], str | None]:
    """The layers member ``name`` claims, and why such a claim contradicts itself.

    A member is identified by its X2 ``TF.FileFunction`` and falls back to
    KiCad's ``<board>-<Layer>.<ext>`` name. When both speak they must agree:
    a plot made for another layer must not be measured as this one.
    """
    short = _member_name(name)
    named = frozenset(layer for layer, pattern in _MEMBER_RE.items() if pattern.search(short))
    declared: frozenset[str] = frozenset()
    mismatch = None
    if function := _FILE_FUNCTION_RE.search(text):
        parts = [part.strip() for part in function[1].split(",")]
        key = (parts[0], parts[-1])
        declared = frozenset(layer for layer, expected in _FILE_FUNCTION.items() if key == expected)
        if named and declared != named:
            mismatch = f"FileFunction is {function[1]}, not the layer its name claims"
    return named or declared, mismatch


def _zip_bytes(archive: zipfile.ZipFile) -> dict[str, tuple[bytes, str | None]]:
    """Every plot member's bytes, or why it could not be read."""
    payloads: dict[str, tuple[bytes, str | None]] = {}
    for member in archive.infolist():
        if member.is_dir() or not _PLOT_SUFFIX_RE.search(_member_name(member.filename)):
            continue
        try:
            payloads[member.filename] = (archive.read(member), None)
        except (OSError, EOFError, zipfile.BadZipFile, RuntimeError, zlib.error) as exc:
            payloads[member.filename] = (b"", f"archive member unreadable: {exc}")
    return payloads


def _member_bytes(
    archive: str | Path | Mapping[str, str] | zipfile.ZipFile | None,
) -> tuple[dict[str, tuple[bytes, str | None]], str | None]:
    """``(member name -> (bytes, read error), archive SHA-256)`` of an archive's plots.

    A directory is read like a ZIP of loose members and has no archive digest;
    a mapping is taken as the members themselves. ``None`` is no archive.
    """
    if archive is None:
        return {}, None
    if isinstance(archive, Mapping):
        return {name: (text.encode("utf-8"), None) for name, text in archive.items()}, None
    if isinstance(archive, zipfile.ZipFile):
        return _zip_bytes(archive), None
    source = Path(archive)
    if source.is_dir():
        return {
            path.name: (path.read_bytes(), None)
            for path in sorted(source.iterdir())
            if path.is_file() and _PLOT_SUFFIX_RE.search(path.name)
        }, None
    data = source.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as opened:
        return _zip_bytes(opened), hashlib.sha256(data).hexdigest()


def _load_copper(payloads: Mapping[str, tuple[bytes, str | None]]) -> dict[str, _Copper]:
    """Select each exposed copper layer by its member's claim, then read it."""
    coppers = {layer: _Copper(layer) for layer in LAYERS}
    claims: dict[str, list[str]] = {layer: [] for layer in LAYERS}
    mismatches: dict[str, str] = {}
    for name, (data, error) in payloads.items():
        layers, mismatch = _claim(name, "" if error else data.decode("utf-8", errors="replace"))
        if mismatch:
            mismatches[name] = mismatch
        for layer in layers:
            claims[layer].append(name)
    for layer, copper in coppers.items():
        found = sorted(claims[layer])
        if not found:
            copper.problem = "no archive member for this layer"
        elif len(found) > 1:
            copper.problem = "ambiguous archive members: " + ", ".join(found)
        else:
            copper.member = found[0]
            data, error = payloads[found[0]]
            copper.problem = error or mismatches.get(found[0])
            if copper.problem is None:
                copper.sha256 = hashlib.sha256(data).hexdigest()
                copper.problem = _read_copper(copper, data)
    return coppers


def _read_copper(copper: _Copper, data: bytes) -> str | None:
    """Fill ``copper`` from one member's bytes; returns why it could not be read."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "member is not text"
    try:
        parsed = parse_gerber_geometry(text, with_features=True)
    except ValueError as exc:
        return f"unreadable Gerber: {exc}"
    copper.features = parsed.features
    copper.resolution_mm = parsed.resolution_mm
    return None


# --------------------------------------------------------------------------- one face


@dataclass
class _FaceMeasurement:
    """The different-net pairs within reach on one face, and what could not be judged."""

    copper: _Copper
    reach_mm: float | None = None
    reasons: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    unattributed_in_reach: int = 0
    unresolved_in_reach: int = 0
    candidate_pairs: int = 0
    findings: list[dict[str, Any]] = field(default_factory=list)

    @property
    def status(self) -> str:
        return INCOMPLETE if self.reasons else COMPLETE

    def flag(self, reason: str, detail: str) -> None:
        self.reasons.append(reason)
        self.details.append(detail)

    def record(self) -> dict[str, Any]:
        features = self.copper.features
        unattributed = sum(f.net is None for f in features)
        return {
            "layer": self.copper.layer,
            "member": self.copper.member,
            "sha256": self.copper.sha256,
            "status": self.status,
            "reasons": list(self.reasons),
            "detail": "; ".join(self.details) or None,
            "features": len(features),
            "attributed": len(features) - unattributed,
            "unattributed": unattributed,
            "unattributed_in_reach": self.unattributed_in_reach,
            "unresolved_in_reach": self.unresolved_in_reach,
            "reach_mm": self.reach_mm,
            "candidate_pairs": self.candidate_pairs,
            "findings": len(self.findings),
        }


def _kind(feature: GerberFeature) -> str:
    """``trace``, ``region``, ``pad`` or ``via``: what the plotted object is.

    A flash that names a component is a pad. One that names none is a via
    flash: a KiCad plot writes a via with its net attribute only.
    """
    if feature.operation == "draw":
        return "trace"
    if feature.operation == "region":
        return "region"
    if feature.pad and feature.pad[0]:
        return "pad"
    return "via"


def _describe(feature: GerberFeature) -> dict[str, Any]:
    reference, number = (feature.pad[0], feature.pad[1]) if feature.pad else (None, None)
    return {
        "kind": _kind(feature),
        "net": feature.net,
        "component": reference or feature.component,
        "pad": number,
        "index": feature.index,
    }


def _finding(
    copper: _Copper,
    spec: Tolerance,
    origin: tuple[float, float],
    features: list[GerberFeature],
    geometries: list[Any],
    left: int,
    right: int,
    gap: float,
    target: PairTarget,
) -> dict[str, Any]:
    a, b = features[left], features[right]
    on_a, on_b = nearest_points(geometries[left], geometries[right])
    overlap = 0.0
    if gap <= _CONTACT_MM:
        overlap = geometries[left].intersection(geometries[right]).area
    bound = spec.bound_mm(gap)
    return {
        "face": FACE_OF[copper.layer],
        "layer": copper.layer,
        "net_a": a.net,
        "net_b": b.net,
        "a": _describe(a),
        "b": _describe(b),
        "nominal_gap_mm": round(gap, 6),
        **spec.allowance_fields(gap),
        "bound_mm": round(bound, 6),
        **target.to_dict(),
        "margin_mm": round(bound - target.mm, 6),
        "overlap_mm2": round(overlap, 9),
        "closest_points_mm": [
            [round(on_a.x + origin[0], 6), round(on_a.y + origin[1], 6)],
            [round(on_b.x + origin[0], 6), round(on_b.y + origin[1], 6)],
        ],
    }


def _unresolved_detail(count: int, classes: _Classes) -> str:
    why = f" ({classes.problem})" if classes.problem else ""
    return (
        f"{count} named net object(s) plotted on this face resolve to no net class{why}, "
        "so a pair among them may be judged against too small a target or not reported"
    )


def _measure_face(
    copper: _Copper, spec: Tolerance, origin: tuple[float, float], classes: _Classes
) -> _FaceMeasurement:
    """Every different-net pair on the face whose bound is below its own target.

    The bounding-box query uses the reach of the largest target any pair on
    the face can have -- the explicit floor or a plotted net's class
    clearance -- and each pair is then judged against its own. Self-pairs are
    dropped, the same named net is excluded, copper with no net attribute is
    counted as unattributed rather than guessed, and a named net that
    resolves to no class is counted rather than given one.
    """
    measurement = _FaceMeasurement(copper)
    if copper.problem:
        measurement.flag(MISSING_ARTWORK, copper.problem)
        return measurement
    features = list(copper.features)
    nets = np.array([feature.net for feature in features], dtype=object)
    reach = _face_reach(spec, classes.targets, nets)
    measurement.reach_mm = None if reach is None else round(reach, 6)
    named = sum(net is not None for net in nets)
    if reach is None:
        if named:
            why = f" ({classes.problem})" if classes.problem else ""
            measurement.flag(
                UNRESOLVED_CLASS,
                "no target: no explicit target was given and no net plotted on this face "
                f"resolves to a net class{why}",
            )
        return measurement
    # A project whose classes could not be resolved is a coverage gap on every face
    # that plots a named net, whether or not the explicit floor's reach happens to
    # find a pair: the pairs the missing classes would have judged are not measured.
    project_failed = False
    if classes.problem is not None and named:
        project_failed = True
        measurement.unresolved_in_reach = named
        measurement.flag(UNRESOLVED_CLASS, _unresolved_detail(named, classes))
    if len(features) < 2:
        return measurement
    geometries = [feature.geometry for feature in features]
    tree = STRtree(geometries)
    hits = tree.query(geometries, predicate="dwithin", distance=reach + _QUERY_SLACK_MM)
    left, right = hits[0], hits[1]
    keep = left < right
    left, right = left[keep], right[keep]
    if not len(left):
        return measurement
    net_a, net_b = nets[left], nets[right]
    unknown = np.array([net is None for net in net_a]) | np.array([net is None for net in net_b])
    same = np.array(
        [a is not None and a == b and a != NO_NET for a, b in zip(net_a, net_b, strict=True)]
    )
    measure = ~unknown & ~same
    measurement.candidate_pairs = int(measure.sum())
    if unknown.any():
        flagged = {int(i) for i in left[unknown]} | {int(j) for j in right[unknown]}
        measurement.unattributed_in_reach = sum(features[i].net is None for i in flagged)
        measurement.flag(
            UNATTRIBUTED_COPPER,
            f"{measurement.unattributed_in_reach} copper object(s) plotted without an X2 net "
            f"attribute lie within the {reach:.3f} mm reach of another object, so a "
            "different-net pair among them may be unreported",
        )
    if classes.in_use and not project_failed:
        unclassed = np.array([net is not None and net not in classes.targets for net in nets])
        unresolved = measure & (unclassed[left] | unclassed[right])
        if unresolved.any():
            touched = {int(i) for i in left[unresolved]} | {int(j) for j in right[unresolved]}
            measurement.unresolved_in_reach = sum(bool(unclassed[i]) for i in touched)
            measurement.flag(
                UNRESOLVED_CLASS, _unresolved_detail(measurement.unresolved_in_reach, classes)
            )
    chosen_left, chosen_right = left[measure], right[measure]
    if not len(chosen_left):
        return measurement
    array = np.array(geometries, dtype=object)
    gaps = shapely.distance(array[chosen_left], array[chosen_right])
    targets = [
        _pair_target(spec, classes.targets, features[i].net, features[j].net)
        for i, j in zip(chosen_left, chosen_right, strict=True)
    ]
    # A pair with no target at all (NaN) is never a finding; it is reported as unresolved.
    wanted = np.array([target.mm if target is not None else np.nan for target in targets])
    below = spec.bound_mm(gaps) < wanted
    for position in np.flatnonzero(below):
        target = targets[position]
        if target is None:
            continue
        i, j = int(chosen_left[position]), int(chosen_right[position])
        measurement.findings.append(
            _finding(
                copper, spec, origin, features, geometries, i, j, float(gaps[position]), target
            )
        )
    return measurement


# --------------------------------------------------------------------------- record


def _origin(plot_origin_mm: tuple[float, float]) -> tuple[float, float]:
    values = []
    for value in plot_origin_mm:
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("plot_origin_mm must be finite")
        values.append(value)
    return (values[0], values[1])


def _record(
    spec: Tolerance,
    archive_name: str | None,
    archive_sha256: str | None,
    origin: tuple[float, float],
    classes: _Classes = _NO_CLASSES,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "archive": archive_name,
        "archive_sha256": archive_sha256,
        "coordinate_frame": "sheet-absolute, y down, mm",
        "plot_origin_mm": [origin[0], origin[1]],
        "model": spec.to_dict(),
        "targets": {
            "net_classes": {
                net: {"clearance_mm": cls.clearance, "source_class": cls.source_class}
                for net, cls in sorted(classes.targets.items())
            },
            "problem": classes.problem,
        },
        "faces": {},
        "findings": [],
        "summary": {"findings": 0, "by_face": {}},
        "coverage": {"status": INCOMPLETE, "reasons": []},
    }


def _who(side: dict[str, Any]) -> str:
    text = f"{side['net'] or '(no net)'} {side['kind']}"
    if side["component"]:
        text += f" {side['component']}"
        if side["pad"]:
            text += f"/{side['pad']}"
    return text


def _mm(value: float) -> str:
    """A millimetre to 5 decimals without trailing zeros: ``110.5``, ``62.28702``."""
    return f"{value:.5f}".rstrip("0").rstrip(".")


def _describe_finding(row: dict[str, Any]) -> str:
    (ax, ay), (bx, by) = row["closest_points_mm"]
    return (
        f"{row['face']} {row['layer']}: {_who(row['a'])} to {_who(row['b'])}: "
        f"{row['nominal_gap_mm']:.5f} mm nominal, {row['bound_mm']:.5f} mm bound "
        f"< {row['target_mm']:g} mm target ({row['target_source']}; "
        f"margin {row['margin_mm']:+.5f} mm) "
        f"between ({_mm(ax)}, {_mm(ay)}) and ({_mm(bx)}, {_mm(by)})"
    )


def _details(data: dict[str, Any]) -> str:
    """The listing ``kct export`` prints for a non-OK result.

    Each face line carries its coverage reason by name, so what ``data`` says
    can be found in the console output too.
    """
    parts: list[str] = []
    for face, info in data["faces"].items():
        if MISSING_ARTWORK in info["reasons"]:
            parts.append(
                f"{face} {info['layer']}: not measured ({MISSING_ARTWORK}: {info['detail']})"
            )
            continue
        if info["reach_mm"] is None:
            parts.append(
                f"{face} {info['layer']}: not measured ({UNRESOLVED_CLASS}: {info['detail']})"
            )
            continue
        text = (
            f"{face} {info['layer']}: {info['attributed']} attributed object(s), "
            f"{info['candidate_pairs']} different-net pair(s) within reach, "
            f"{info['findings']} below target"
        )
        if UNATTRIBUTED_COPPER in info["reasons"]:
            text += (
                f" ({UNATTRIBUTED_COPPER}: {info['unattributed_in_reach']} object(s) within reach)"
            )
        if UNRESOLVED_CLASS in info["reasons"]:
            text += f" ({UNRESOLVED_CLASS}: {info['unresolved_in_reach']} object(s) within reach)"
        parts.append(text)
    rows: list[dict[str, Any]] = data["findings"]
    parts.extend(_describe_finding(row) for row in rows[:_DETAIL_ROWS])
    if len(rows) > _DETAIL_ROWS:
        parts.append(f"... and {len(rows) - _DETAIL_ROWS} more in data.findings")
    return "; ".join(parts)


def _finish(data: dict[str, Any]) -> PreflightResult:
    """Turn a measured or unmeasured record into the appended preflight result."""
    findings: list[dict[str, Any]] = data["findings"]
    reasons: list[str] = data["coverage"]["reasons"]
    model = data["model"]
    explicit = model["target_mm"]
    idle = all(
        MISSING_ARTWORK in info["reasons"] or info["reach_mm"] is None
        for info in data["faces"].values()
    )
    if idle:
        listed = f" ({', '.join(reasons)})" if reasons else ""
        message = f"Exposed space screen not measured{listed}"
    else:
        if data["targets"]["net_classes"]:
            floor = f", at least the {explicit:g} mm target" if explicit is not None else ""
            target = f"their net-pair net-class targets{floor}"
        else:
            target = f"the {explicit:g} mm target"
        judged = (
            f"{target} at {model['tolerance']} ({ROUTING_TARGET}; "
            "a layout target, not an insulation verdict)"
        )
        if findings:
            noun = "gap" + ("" if len(findings) == 1 else "s")
            verb = "falls" if len(findings) == 1 else "fall"
            message = (
                f"Exposed space screen: {len(findings)} different-net {noun} on the shipped "
                f"copper {verb} below {judged}"
            )
        else:
            message = (
                "Exposed space screen: no different-net gap on the shipped copper falls below "
                f"{judged}"
            )
        message += (
            f" (coverage incomplete: {', '.join(reasons)})" if reasons else " (coverage complete)"
        )
    status: Literal["OK", "WARN"] = "WARN" if reasons or findings else "OK"
    return PreflightResult(CHECK_NAME, status, message, _details(data), data)


def unmeasured_exposed_space_screen(
    reasons: Iterable[str],
    spec: Tolerance,
    *,
    archive_name: str | None = None,
    archive_sha256: str | None = None,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
) -> PreflightResult:
    """The result for an export whose archive could not be measured at all.

    Args:
        reasons: Why nothing was measured (``archive_missing``, ``archive_unreadable``).
        spec: The opt-in specification, recorded with the result.
        archive_name: Bundle-relative archive name, when it is known.
        archive_sha256: SHA-256 of the archive, when it was hashed.
        plot_origin_mm: Where the export's plot put its origin, in the sheet frame.

    Returns:
        A ``WARN`` result whose faces are unmeasured and whose coverage is incomplete.
    """
    origin = _origin(plot_origin_mm)
    data = _record(spec, archive_name, archive_sha256, origin)
    detail = "; ".join(reasons)
    for layer in LAYERS:
        measurement = _measure_face(_Copper(layer, problem=detail), spec, origin, _NO_CLASSES)
        data["faces"][FACE_OF[layer]] = measurement.record()
    data["coverage"] = {
        "status": INCOMPLETE,
        "reasons": [f"{layer}:{MISSING_ARTWORK}" for layer in LAYERS],
    }
    return _finish(data)


def measure_exposed_space_screen(
    archive: str | Path | Mapping[str, str] | zipfile.ZipFile | None,
    spec: Tolerance,
    *,
    plot_origin_mm: tuple[float, float] = (0.0, 0.0),
    archive_name: str | None = None,
    archive_sha256: str | None = None,
    project: Mapping[str, Any] | Path | str | None = None,
) -> PreflightResult:
    """Measure the shipped archive's exposed copper against ``spec``.

    Args:
        archive: The Gerber ZIP the package will ship, a directory holding the
            same members loose, a mapping of member names to their text, or
            ``None`` for a package with no Gerbers.
        spec: The sourced tolerance and explicit floor; see :class:`SpaceReduction`
            and :class:`EdgeAllowance`.
        plot_origin_mm: Where kicad-cli put the plot's origin in the sheet
            frame (``--use-drill-file-origin`` shifts the artwork by the
            board's aux origin). Only the reported locations depend on it.
        archive_name: Bundle-relative archive name for the record; defaults to
            the file's own name.
        archive_sha256: Archive digest for the record when ``archive`` is not
            a file (a mapping or an open ZIP carries none of its own).
        project: The board's ``.kicad_pro`` (its data, or the file's path),
            whose net classes give each net pair its target; see
            :func:`class_targets_for`. ``None`` judges every pair against the
            explicit floor alone.

    Returns:
        The ``exposed_space_screen`` result to append to ``preflight_results``.
    """
    origin = _origin(plot_origin_mm)
    source = Path(archive) if isinstance(archive, (str, Path)) else None
    problem = None
    payloads: dict[str, tuple[bytes, str | None]] = {}
    digest = None
    try:
        payloads, digest = _member_bytes(archive)
    except (OSError, zipfile.BadZipFile) as exc:
        problem = f"Gerber archive unreadable: {exc}"
    coppers = (
        {layer: _Copper(layer, problem=problem) for layer in LAYERS}
        if problem
        else _load_copper(payloads)
    )
    names = sorted(
        {f.net for copper in coppers.values() for f in copper.features if f.net is not None}
    )
    classes = class_targets_for(project, names)
    data = _record(
        spec,
        archive_name or (source.name if source is not None else None),
        archive_sha256 or digest,
        origin,
        classes,
    )
    reasons: list[str] = []
    for layer in LAYERS:
        measurement = _measure_face(coppers[layer], spec, origin, classes)
        data["faces"][FACE_OF[layer]] = measurement.record()
        data["findings"].extend(measurement.findings)
        reasons.extend(f"{layer}:{reason}" for reason in data["faces"][FACE_OF[layer]]["reasons"])
    data["findings"].sort(
        key=lambda row: (
            LAYERS.index(row["layer"]),
            row["nominal_gap_mm"],
            row["net_a"] or "",
            row["net_b"] or "",
            row["closest_points_mm"],
        )
    )
    data["summary"] = {
        "findings": len(data["findings"]),
        "by_face": {face: info["findings"] for face, info in data["faces"].items()},
    }
    data["coverage"] = {"status": INCOMPLETE if reasons else COMPLETE, "reasons": list(reasons)}
    return _finish(data)
