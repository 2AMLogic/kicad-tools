"""``kct route-link``: route individual links between chosen endpoints (Issue #8310).

``kct route --complete`` can leave a few links open on a congested board, and
``route-auto`` only takes a net or a region.  This command targets one link at
a time -- a pad or an ``x,y`` point at each end, an optional forced via, an
optional layer allow-list -- and routes it with
:func:`kicad_tools.router.link_router.route_link`, the router the oracle
completion loop already uses, so the pairwise-clearance and edge rules live in
exactly one place.

``--probe`` is the read-only form: it reports a path (length, via count) or the
blocking item per link and never writes the board.

Without ``--probe`` links are committed one at a time (Issue #8314).  After
each, kicad-cli DRC (on the pinned evidence toolchain) and the pairwise creepage
census run on the board with that link added; a link that introduces a DRC
violation or a failing census pair absent from the last accepted state is
rolled back alone (the board file restored to its pre-link bytes) and later
links route against the board as it really is.  Exit 1 if any link was rolled
back or unroutable; exit 2 (nothing written) when the pinned kicad-cli is
unavailable.

``--join-track`` (Issue #10486) opts one link in to end on a track that is
already electrically connected to the destination pad, at a junction outside
every pad, instead of entering the pad -- a second track entering a pad corner
leaves slivers at the pad's mask opening.  The exact-endpoint default is kept
for intentional routes such as Kelvin sensing.  The chosen junction and its
layer are reported per link, the host track is split there when the link is
committed, and the ordinary pad route is kept when no such branch routes.

Coordinates on the command line are the board file's (absolute) millimetres,
as KiCad shows them.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import shutil
import stat
import sys
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.router.current_paths import CurrentPathSpec
    from kicad_tools.router.link_router import LinkRoute, LinkRouteRules, PlaneCorridor
    from kicad_tools.schema.pcb import PCB

from .format_options import FORMAT_JSON, emit_json, stdout_to_stderr_when

__all__ = [
    "EndSpec",
    "LinkSpec",
    "LinkSpecError",
    "LinkAction",
    "ViaAtAction",
    "LinkLayersAction",
    "JoinTrackAction",
    "PlaneCorridorAction",
    "NetClearanceAction",
    "add_route_link_arguments",
    "parse_link_spec",
    "run_route_link_command",
]


class LinkSpecError(ValueError):
    """A ``--link`` / ``--via-at`` / ``--link-layers`` value could not be parsed."""


@dataclass
class EndSpec:
    """One link end: a footprint pad or a point on same-net copper."""

    ref: str | None = None
    pad: str | None = None
    xy: tuple[float, float] | None = None
    layer: str | None = None

    def describe(self) -> str:
        where = f"{self.ref}.{self.pad}" if self.xy is None else f"{self.xy[0]:g},{self.xy[1]:g}"
        return f"{where}@{self.layer}" if self.layer else where


@dataclass
class LinkSpec:
    """One requested link, with the options that follow it on the command line."""

    net: str
    a: EndSpec
    b: EndSpec
    via_at: tuple[float, float] | None = None
    layers: list[str] | None = None
    #: ``--join-track`` (Issue #10486): end B names a pad whose electrically
    #: connected track the link joins, outside every pad, instead of the pad.
    join_track: bool = False
    #: ``--net-clearance NET=MM`` entries that follow this ``--link`` (Issue #8546).
    net_clearance: list[str] = field(default_factory=list)
    text: str = field(default="", compare=False)
    current_path: str | None = None
    branch: _BranchSizing | None = field(default=None, compare=False)
    plane_corridor: PlaneCorridor | None = None

    def relative_corridor(self, origin: tuple[float, float]) -> PlaneCorridor | None:
        corridor = self.plane_corridor
        if corridor is None:
            return None
        ox, oy = origin
        return replace(
            corridor,
            x0=corridor.x0 - ox,
            y0=corridor.y0 - oy,
            x1=corridor.x1 - ox,
            y1=corridor.y1 - oy,
        )


@dataclass
class _BranchSizing:
    spec: CurrentPathSpec
    design_rules: DesignRules
    widths: dict[str, float]
    drill: float
    diameter: float


def _parse_xy(text: str) -> tuple[float, float]:
    parts = text.split(",")
    if len(parts) != 2:
        raise LinkSpecError(f"expected x,y, got {text!r}")
    try:
        return (float(parts[0]), float(parts[1]))
    except ValueError as exc:
        raise LinkSpecError(f"expected numeric x,y, got {text!r}") from exc


def _parse_end(token: str) -> EndSpec:
    body, _, layer_text = token.partition("@")
    layer = layer_text or None
    if "@" in token and not layer:
        raise LinkSpecError(f"empty layer after '@' in {token!r}")
    if "," in body:
        return EndSpec(xy=_parse_xy(body), layer=layer)
    ref, dot, pad = body.rpartition(".")
    if not dot or not ref or not pad:
        raise LinkSpecError(f"endpoint {token!r} is neither REF.PAD nor x,y")
    return EndSpec(ref=ref, pad=pad, layer=layer)


def parse_link_spec(text: str) -> LinkSpec:
    """Parse ``"NET REF.PAD|x,y[@layer] REF.PAD|x,y[@layer]"``."""
    tokens = text.split()
    if len(tokens) != 3:
        raise LinkSpecError(
            f"--link needs 'NET END END' (three space-separated fields), got {text!r}"
        )
    return LinkSpec(net=tokens[0], a=_parse_end(tokens[1]), b=_parse_end(tokens[2]), text=text)


class LinkAction(argparse.Action):
    """``--link`` (repeatable): appends to the ordered ``links`` list."""

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            spec = parse_link_spec(values)
        except LinkSpecError as exc:
            parser.error(str(exc))
        links = list(getattr(namespace, self.dest, None) or [])
        links.append(spec)
        setattr(namespace, self.dest, links)


class _ModifierAction(argparse.Action):
    """Base for options that modify the ``--link`` they follow."""

    def _last(self, parser, namespace, option_string):
        links = getattr(namespace, "links", None)
        if not links:
            parser.error(f"{option_string} must follow the --link it applies to")
        assert links  # parser.error() exits; narrows the Any | None for mypy
        return links[-1]


class ViaAtAction(_ModifierAction):
    """``--via-at x,y``: force a waypoint via on the preceding ``--link``."""

    def __call__(self, parser, namespace, values, option_string=None):
        link = self._last(parser, namespace, option_string)
        try:
            link.via_at = _parse_xy(values)
        except LinkSpecError as exc:
            parser.error(f"{option_string}: {exc}")


class CurrentPathAction(_ModifierAction):
    """Select the current-carrying branch for the preceding link."""

    def __call__(self, parser, namespace, values, option_string=None):
        link = self._last(parser, namespace, option_string)
        if link.current_path is not None:
            parser.error("only one --current-path may be selected per --link")
        link.current_path = values


class LinkLayersAction(_ModifierAction):
    """``--link-layers F.Cu[,B.Cu]``: restrict the preceding ``--link``'s layers."""

    def __call__(self, parser, namespace, values, option_string=None):
        link = self._last(parser, namespace, option_string)
        layers = [v for v in values.split(",") if v]
        if not layers:
            parser.error(f"{option_string}: expected a comma-separated layer list")
        link.layers = layers


class JoinTrackAction(_ModifierAction):
    """``--join-track``: the preceding ``--link`` ends on a track joined to its pad."""

    def __call__(self, parser, namespace, values, option_string=None):
        self._last(parser, namespace, option_string).join_track = True


class PlaneCorridorAction(_ModifierAction):
    def __call__(self, parser, namespace, values, option_string=None):
        from kicad_tools.router.link_router import PlaneCorridor

        link = self._last(parser, namespace, option_string)
        layer, _, bounds = values.partition("=")
        if link.plane_corridor is not None:
            parser.error(f"{option_string}: only one rectangle per link")
        try:
            x0, y0, x1, y1 = map(float, bounds.split(","))
        except ValueError:
            parser.error(f"{option_string}: expected LAYER=X0,Y0,X1,Y1")
        if not layer or layer in ("F.Cu", "B.Cu"):
            parser.error(f"{option_string}: expected an inner copper layer")
        if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 >= x1 or y0 >= y1:
            parser.error(f"{option_string}: expected finite bounds with X0<X1 and Y0<Y1")
        link.plane_corridor = PlaneCorridor(layer, x0, y0, x1, y1)


class NetClearanceAction(argparse.Action):
    """``--net-clearance NET=MM``: scoped to the preceding ``--link`` (Issue #8546).

    Before any ``--link`` it stays run-global (applies to every link, as it did
    before per-link scoping); after one it constrains only that link.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        name, eq, value = values.rpartition("=")
        if not eq or not name:
            parser.error(f"{option_string}: expected NET=MM, got {values!r}")
        try:
            float(value)
        except ValueError:
            parser.error(f"{option_string}: MM is not a number in {values!r}")
        links = getattr(namespace, "links", None)
        if links:
            links[-1].net_clearance.append(values)
        else:
            glob = list(getattr(namespace, self.dest, None) or [])
            glob.append(values)
            setattr(namespace, self.dest, glob)


def add_route_link_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach the ``route-link`` arguments to ``parser``."""
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "--link",
        dest="links",
        action=LinkAction,
        metavar="'NET END END'",
        help=(
            "A link to route: 'NET REF.PAD|x,y[@layer] REF.PAD|x,y[@layer]'. "
            "Repeatable; links are routed in the order given. An x,y end must "
            "lie on same-net copper (a via or track). --via-at, --link-layers "
            "and --join-track apply to the --link before them."
        ),
    )
    parser.add_argument(
        "--via-at",
        action=ViaAtAction,
        metavar="X,Y",
        default=None,
        help="Force a waypoint via at X,Y on the preceding --link.",
    )
    parser.add_argument(
        "--link-layers",
        action=LinkLayersAction,
        metavar="LAYERS",
        default=None,
        help="Comma-separated copper layers the preceding --link may use (e.g. F.Cu).",
    )
    parser.add_argument(
        "--join-track",
        action=JoinTrackAction,
        nargs=0,
        default=False,
        help=(
            "End the preceding --link on a straight track electrically connected "
            "to its destination pad, at a junction outside every pad, instead of "
            "in the pad; the track is split there. The junction is reported; the "
            "pad route is kept when no such branch routes."
        ),
    )
    parser.add_argument(
        "--plane-corridor",
        action=PlaneCorridorAction,
        metavar="LAYER=X0,Y0,X1,Y1",
        help="Permit the preceding link's track copper inside this rectangle on one inner "
        "layer (absolute board mm). Commit checks plane connectivity and gap after refill.",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Report per link a path (length, vias) or the blocking item; write nothing.",
    )
    parser.add_argument(
        "--net-class-map",
        dest="net_class_map",
        default=None,
        help="Net-class sidecar JSON classifying the HV nets for the per-link creepage gate",
    )
    parser.add_argument(
        "--net-class",
        dest="net_class",
        default="HV",
        help="Net class naming the HV group for the creepage gate (default: HV)",
    )
    parser.add_argument(
        "--min",
        type=float,
        default=None,
        help=(
            "Required minimum creepage (mm) for the per-link creepage gate; "
            "without it the census gate is skipped"
        ),
    )
    parser.add_argument(
        "--order-thickness-mm",
        type=float,
        metavar="MM",
        help="Nominal finished board thickness for the per-link creepage checks, in mm. "
        "Overrides the purchase thickness in project.kct.",
    )
    parser.add_argument("-o", "--output", help="Write to this file instead of editing in place")
    parser.add_argument("--trace-width", type=float, default=0.2, help="Track width (mm)")
    parser.add_argument(
        "--current-path",
        action=CurrentPathAction,
        metavar="NAME",
        help="Size the preceding link for this declared branch.",
    )
    parser.add_argument(
        "--current-paths",
        type=Path,
        metavar="JSON",
        help="Read branch declarations from this file (default: discover beside board).",
    )
    parser.add_argument(
        "--copper", metavar="OZ", help="Branch copper weight override, e.g. 1 or outer=2,inner=0.5."
    )
    parser.add_argument("--clearance", type=float, default=0.2, help="Clearance floor (mm)")
    parser.add_argument("--via-diameter", type=float, default=0.6, help="Via diameter (mm)")
    parser.add_argument("--via-drill", type=float, default=0.3, help="Via drill (mm)")
    parser.add_argument(
        "--net-clearance",
        action=NetClearanceAction,
        dest="net_clearance",
        default=[],
        metavar="NET=MM",
        help=(
            "Clearance the new copper must keep from NET (mm), e.g. an HV net. "
            "Repeatable; never below --clearance. Scope: after a --link it "
            "applies to that link only; before any --link it applies to every "
            "link. Combined with --voltage-map the larger floor wins."
        ),
    )
    parser.add_argument(
        "--voltage-map",
        dest="voltage_map",
        default=None,
        metavar="JSON",
        help=(
            "Per-net voltage sidecar (as for 'route'/'creepage'). Derives each "
            "link's per-neighbour clearance floor from the pairwise creepage "
            "requirement and makes the per-link creepage gate use the same "
            "requirements, waiving attach-zone pairs whose outside copper clears."
        ),
    )
    parser.add_argument(
        "--creepage-standard",
        dest="creepage_standard",
        default="iec60664",
        help="Creepage standard for --voltage-map (default: iec60664)",
    )
    parser.add_argument(
        "--pollution-degree",
        dest="pollution_degree",
        type=int,
        default=2,
        choices=[1, 2, 3],
        help="IEC pollution degree for --voltage-map (default: 2)",
    )
    parser.add_argument(
        "--material-group",
        dest="material_group",
        default="IIIa",
        choices=["I", "II", "IIIa", "IIIb"],
        help="Insulation material group for --voltage-map (default: IIIa)",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )


def _parse_net_clearances(items: list[str], names: dict[str, int]) -> dict[int, float]:
    by_net: dict[int, float] = {}
    for item in items:
        name, eq, value = item.rpartition("=")
        if not eq or name not in names:
            raise LinkSpecError(f"--net-clearance {item!r}: expected KNOWN_NET=MM")
        try:
            by_net[names[name]] = float(value)
        except ValueError as exc:
            raise LinkSpecError(f"--net-clearance {item!r}: MM is not a number") from exc
    return by_net


def _rules_from_args(args: argparse.Namespace, pcb: Any) -> Any:
    """Run-wide rules; ``--net-clearance`` given before any ``--link`` is folded in."""
    from kicad_tools.router.link_router import LinkRouteRules

    base = LinkRouteRules(
        trace_width=args.trace_width,
        clearance=args.clearance,
        via_size=args.via_diameter,
        via_drill=args.via_drill,
    )
    names = {net.name: num for num, net in pcb.nets.items() if getattr(net, "name", None)}
    pcb_path = Path(args.pcb)
    if pcb_path.with_suffix(".kicad_dru").exists() or pcb_path.with_suffix(".kicad_pro").exists():
        from kicad_tools.router.board_clearance_rules import BoardClearanceRules

        project = BoardClearanceRules.from_board(args.pcb)
        if project.dru_error:
            raise LinkSpecError(project.dru_error)
        if any(rule.value("clearance") is not None for rule in project.dru_rules):
            base = replace(
                base, board_rules=project, net_names={num: name for name, num in names.items()}
            )
        else:
            # Issue #10504: no copper rule, so only the drill floor resolves
            # through the project.  ``board_rules`` stays unset -- its presence
            # is what makes ``_rules_for_link`` drop the authored netclass
            # floors.
            base = replace(base, hole_rules=project)
    if not args.net_clearance:
        return base
    return replace(base, clearance_by_net=_parse_net_clearances(args.net_clearance, names))


def _authored_floors(args: argparse.Namespace) -> dict[str, float]:
    """``{net name: authored netclass clearance}`` from the board's ``.kicad_pro`` (#8650).

    Cached on ``args``.  A missing project yields ``{}``; an unreadable or
    unsupported one raises :class:`LinkSpecError` (never silently ignored).
    """
    cached: dict[str, float] | None = getattr(args, "_authored_clearances", None)
    if cached is not None:
        return cached
    pcb_path = getattr(args, "pcb", None)
    if not pcb_path:
        return {}
    from kicad_tools.core.project_clearance import ProjectClearanceError
    from kicad_tools.router.io import _authored_net_clearances

    pcb = getattr(args, "_pcb_for_floors", None)
    names = {n.name: num for num, n in pcb.nets.items() if getattr(n, "name", None)} if pcb else {}
    try:
        found = _authored_net_clearances(pcb_path, None, names)
    except ProjectClearanceError as exc:
        raise LinkSpecError(f"project netclass clearances unusable: {exc}") from exc
    args._authored_clearances = found
    return found


def _ceil_dimension(mm: float) -> float:
    """Round up to a board-writer increment, preserving exact hundredths."""
    if not math.isfinite(mm):
        raise ValueError("branch copper dimensions must be finite")
    rounded = round(mm, 2)
    return rounded if rounded >= mm else round(rounded + 0.01, 2)


def _resolve_branches(args: argparse.Namespace, pcb: Any, links: list[LinkSpec]) -> None:
    from kicad_tools.manufacturers import get_profile
    from kicad_tools.physics.ampacity import required_widths_for, via_drill_for_current
    from kicad_tools.physics.stackup import stackup_copper_oz
    from kicad_tools.router.current_paths import (
        discover_current_paths_sidecar,
        load_current_path_specs,
    )

    from .copper_weight import parse_copper_weight_arg

    path = args.current_paths or discover_current_paths_sidecar(args.pcb)
    if path is None:
        raise LinkSpecError(
            "--current-path needs a current_paths.json sidecar or --current-paths FILE"
        )
    try:
        specs = load_current_path_specs(path)
        outer, inner = stackup_copper_oz(pcb)
        cli_outer, cli_inner = (
            parse_copper_weight_arg(args.copper) if args.copper is not None else (None, None)
        )
        outer = cli_outer if cli_outer is not None else outer
        inner = cli_inner if cli_inner is not None else inner
        if not all(math.isfinite(x) for x in (outer, inner) if x is not None):
            raise ValueError("copper weights must be finite")
        # Use the same manufacturer defaults as check for undeclared layers.
        profile = get_profile("jlcpcb").get_design_rules(
            len(pcb.copper_layers), outer or 1.0, strict=False
        )
        design = replace(
            profile,
            outer_copper_oz=outer or profile.outer_copper_oz,
            inner_copper_oz=inner or profile.inner_copper_oz,
        )
        for link in links:
            if link.current_path is None:
                continue
            matches = [s for s in specs if s.name == link.current_path]
            if not matches:
                raise ValueError(f"unknown current path {link.current_path!r}")
            if len(matches) != 1:
                raise ValueError(f"ambiguous current path {link.current_path!r}")
            branch = matches[0]
            if branch.net_name != link.net:
                raise ValueError(
                    f"current path {branch.name!r} is on {branch.net_name!r}, link is on {link.net!r}"
                )
            amps = branch.thermal_design_current().current_a
            if not math.isfinite(amps):
                raise ValueError(f"current path {branch.name!r} requires a finite current")
            required = required_widths_for(pcb, amps, design)
            # The board writer rounds dimensions to hundredths of a millimetre.
            # Size the search for the actual copper and preserve the annular ring.
            widths = {
                layer: _ceil_dimension(max(args.trace_width, mm)) for layer, mm in required.items()
            }
            drill = _ceil_dimension(max(args.via_drill, via_drill_for_current(amps)))
            ring = max(profile.min_annular_ring_mm, (args.via_diameter - args.via_drill) / 2)
            diameter = _ceil_dimension(max(args.via_diameter, round(drill + 2 * ring, 12)))
            link.branch = _BranchSizing(branch, design, widths, drill, diameter)
    except (OSError, ValueError, OverflowError, AttributeError) as exc:
        raise LinkSpecError(f"--current-path: {exc}") from exc


def _rules_for_link(args: argparse.Namespace, pcb: Any, base: Any, spec: LinkSpec) -> Any:
    """``base`` plus this link's voltage-map-derived and ``--net-clearance`` floors.

    Per neighbour net the larger of the run-global, voltage-map and link-scoped
    floors wins.  Returns ``base`` itself when nothing applies (no-flag path
    unchanged).
    """
    required = getattr(args, "_pairwise_required", None)
    voltages = getattr(args, "_pairwise_voltages", None)
    if spec.branch is not None:
        base = replace(
            base,
            width_by_layer=spec.branch.widths,
            via_drill=spec.branch.drill,
            via_size=spec.branch.diameter,
        )
    args._pcb_for_floors = pcb
    # Project rules (netclass + .kicad_dru) are resolved per pair by
    # ``board_rules``; authored netclass floors would override a lower pair exception.
    authored = _authored_floors(args)  # Validate the project even with active .kicad_dru rules.
    if base.board_rules is not None:
        authored = {}
    if voltages is None and not spec.net_clearance and not authored:
        return base
    names = {net.name: num for num, net in pcb.nets.items() if getattr(net, "name", None)}
    floors: dict[int, float] = dict(base.clearance_by_net or {})

    def raise_floor(num: int, mm: float) -> None:
        floors[num] = max(floors.get(num, 0.0), mm)

    if voltages is not None:
        from kicad_tools.creepage.standards import StandardLookupError
        from kicad_tools.placement.hv_domains import build_required_by_domain_pair
        from kicad_tools.router.pairwise_clearance import _norm_net_key

        pair_bounds = getattr(args, "_pairwise_pair_bounds", None)
        intervals = getattr(args, "_pairwise_intervals", None) or {}
        selected = _census_selected_nets(args, pcb)
        me = _norm_net_key(spec.net)
        for name, num in names.items():
            other = _norm_net_key(name)
            if other == me:
                continue
            pair = (me, other) if me <= other else (other, me)
            bound = (pair_bounds or {}).get(frozenset((me, other)))
            mm = (required or {}).get(pair)
            if mm is None and (bound is not None or me not in voltages or other not in voltages):
                # A net absent from the map is 0 V, as in the creepage census
                # (compute_creepage_census); fail closed on the same pair the gate
                # checks instead of silently falling back to --clearance (#8546).
                # An authored _pair_bounds cap names this pair the same way the
                # census sees it, so it must bound |ΔV| here too (#9644).
                # Census agreement (#9644 review): the gate audits a pair only
                # when it selected at least one of the two nets (resolve_hv_nets:
                # class, name, or worst-case |V| vs the board edge) and then
                # scores the selected pair at the capped, interval-aware ΔV
                # (max(|a.hi-b.lo|, |b.hi-a.lo|), unmapped nets degenerate at
                # 0 V) with no threshold of its own.  Replicating exactly that:
                # a cap on two low-voltage nets the census never selected must
                # not raise their floor, while a class/name-selected
                # sub-threshold net still gets its census floor against an
                # omitted neighbour.
                if me not in selected and other not in selected:
                    continue
                va = voltages.get(me, 0.0)
                vb = voltages.get(other, 0.0)
                lo_a, hi_a = intervals.get(me, (va, va))
                lo_b, hi_b = intervals.get(other, (vb, vb))
                dv = max(abs(hi_a - lo_b), abs(hi_b - lo_a))
                if bound is not None:
                    dv = min(dv, bound[0])
                if dv == 0.0:
                    continue
                try:
                    mm = build_required_by_domain_pair(
                        {me: va, other: vb},
                        standard_id=getattr(args, "creepage_standard", "iec60664"),
                        pollution_degree=getattr(args, "pollution_degree", 2),
                        material_group=getattr(args, "material_group", "IIIa"),
                        hv_threshold=0.0,
                        pair_bounds=pair_bounds,
                        domain_intervals=intervals or None,
                    ).get(pair)
                except StandardLookupError as exc:
                    raise LinkSpecError(
                        f"--voltage-map creepage lookup failed for {spec.net!r} vs {name!r}: {exc}"
                    ) from exc
            if mm:
                raise_floor(num, float(mm))
    # Issue #8650: KiCad uses max(own class, neighbour class) per pair.
    authored_nums: set[int] = set()
    if authored:
        own = authored.get(spec.net, 0.0)
        for name, num in names.items():
            if name == spec.net:
                continue
            mm = max(own, authored.get(name, 0.0))
            if mm > 0.0:
                raise_floor(num, mm)
                authored_nums.add(num)
    for num, mm in _parse_net_clearances(spec.net_clearance, names).items():
        raise_floor(num, mm)
    relax: frozenset[int] = frozenset()
    attach_zones: Any = ()
    if voltages is not None:
        # Issue #8573: map-derived floors relax inside attach zones, as the
        # census waives them; an explicit --net-clearance floor never relaxes.
        from kicad_tools.router.pairwise_clearance import build_attach_zones

        explicit = (
            set(base.clearance_by_net or {})
            | set(_parse_net_clearances(spec.net_clearance, names))
            | authored_nums
        )
        relax = frozenset(n for n in floors if n not in explicit)
        attach_zones = build_attach_zones(pcb.footprints)
    return replace(
        base,
        clearance_by_net=floors,
        attach_zones=attach_zones,
        attach_relax_nets=relax,
        net_names={num: name for name, num in names.items()},
    )


def _resolve_end(
    pcb: Any, end: EndSpec, net_number: int, net: str, origin: tuple[float, float]
) -> tuple[Any, str | None]:
    """The :class:`LinkTerminal` for ``end``, or ``(None, why)``."""
    from kicad_tools.router.link_router import terminal_at_copper, terminal_for_pad
    from kicad_tools.router.pad_geometry import routing_pad_chamfer

    if end.xy is None:
        assert end.ref is not None and end.pad is not None
        term = terminal_for_pad(pcb, end.ref, end.pad)
        fp = pcb.get_footprint(end.ref)
        pad = next((p for p in fp.pads if str(p.number) == str(end.pad)), None) if fp else None
        if term is None:
            if pad is not None and routing_pad_chamfer(pad) is None:
                return None, (
                    f"pad {end.ref}.{end.pad} has an unsupported chamfer definition "
                    "(expected named corners and a finite ratio from 0 to 0.5)"
                )
            return None, f"pad {end.ref}.{end.pad} not found (or has no copper layer)"
        if pad is not None and pad.net_number != net_number:
            return None, f"pad {end.ref}.{end.pad} is on net {pad.net_name!r}, not {net!r}"
    else:
        point = (end.xy[0] - origin[0], end.xy[1] - origin[1])
        term = terminal_at_copper(pcb, net_number, point, end.layer, "via")
        if term is None:
            term = terminal_at_copper(pcb, net_number, point, end.layer, "track")
        if term is None:
            where = f" on {end.layer}" if end.layer else ""
            return None, f"no {net!r} via or track at {end.xy[0]:g},{end.xy[1]:g}{where}"
    if end.layer is not None:
        if end.layer not in term.layers:
            return None, f"{end.describe()} has no copper on layer {end.layer}"
        term = replace(term, layers={end.layer: term.layers[end.layer]})
    return term, None


def _route_length(route: Any) -> float:
    return sum(math.hypot(x2 - x1, y2 - y1) for x1, y1, x2, y2, _ in route.segments)


def _commit_to_model(model: Any, route: Any, net_number: int, origin: tuple[float, float]) -> None:
    """Make later links see the same copper they would reload from the file."""
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

    from kicad_tools.router.link_router import _Item, _written_point
    from kicad_tools.schema.pcb import Segment
    from kicad_tools.sexp.builders import fmt

    for x1, y1, x2, y2, layer in route.segments:
        start = _written_point(x1, y1, origin, route.coordinate_digits)
        end = _written_point(x2, y2, origin, route.coordinate_digits)
        if start == end:
            continue
        width = fmt(route.width_for(layer))
        model.extra_segments.append(Segment(start, end, width, layer, net_number))
        model.items.append(_Item(net_number, {layer: LineString([start, end]).buffer(width / 2)}))
    for vx, vy in route.vias:
        vx, vy = _written_point(vx, vy, origin, route.coordinate_digits)
        size = fmt(route.via_size)
        disk = Point(vx, vy).buffer(size / 2)
        model.items.append(_Item(net_number, dict.fromkeys(model.copper, disk)))
        model.drills.append((vx, vy, fmt(route.via_drill)))
        model.extra_vias.append((vx, vy, size, net_number))


def _junction_report(junction: Any, origin: tuple[float, float]) -> dict[str, Any]:
    """The junction in the board file's millimetres, as the writer will keep them."""
    x, y = junction.file_point(origin)
    return {"x": x, "y": y, "layer": junction.layer}


def _route_one(
    args: argparse.Namespace,
    pcb: Any,
    model: Any,
    rules: Any,
    spec: LinkSpec,
    origin: tuple[float, float],
    net_ids: dict[str, int],
) -> tuple[dict[str, Any], Any]:
    """Probe/route one link; returns ``(report entry, LinkRoute | None)``."""
    from kicad_tools.router.link_router import (
        explain_link_failure,
        route_link,
        route_link_junction,
        route_link_via,
    )

    rules = _rules_for_link(args, pcb, rules, spec)
    entry: dict[str, Any] = {
        "link": f"{spec.net} {spec.a.describe()} {spec.b.describe()}",
        "net": spec.net,
        "routable": False,
    }
    if spec.branch is not None:
        entry.update(
            current_path=spec.current_path,
            widths_mm=spec.branch.widths,
            via_diameter_mm=rules.via_size,
            via_drill_mm=rules.via_drill,
        )
    net_number = net_ids.get(spec.net)
    if net_number is None:
        entry["reason"] = f"net {spec.net!r} not on the board"
        return entry, None
    allowed = None
    if spec.layers is not None:
        known = set(model.copper)
        bad = [layer for layer in spec.layers if layer not in known]
        if bad:
            entry["reason"] = f"unknown copper layer(s) {', '.join(bad)}"
            return entry, None
        allowed = spec.layers
    if spec.join_track and (spec.b.xy is not None or spec.via_at is not None):
        entry["reason"] = "--join-track needs a pad as the destination and no --via-at"
        return entry, None
    corridor = spec.relative_corridor(origin)
    if corridor is not None and corridor.layer not in model.copper:
        entry["reason"] = f"unknown corridor layer {corridor.layer}"
        return entry, None
    ta, why = _resolve_end(pcb, spec.a, net_number, spec.net, origin)
    destination = replace(spec.b, layer=None) if spec.join_track else spec.b
    tb, why_b = _resolve_end(pcb, destination, net_number, spec.net, origin)
    if ta is None or tb is None:
        entry["reason"] = why or why_b
        return entry, None

    def _no_allowed_copper(ends: tuple[tuple[str, Any], ...]) -> str | None:
        if allowed is None:
            return None
        for label, term in ends:
            if not any(layer in allowed for layer in term.layers):
                return f"endpoint {label} has no copper on the allowed layers {','.join(allowed)}"
        return None

    # Issue #10486: a joined track may reach the destination pad on a layer
    # the pad itself lacks, so its own layers are checked only if the pad
    # route is what is left.
    why_layers = _no_allowed_copper((("A", ta),) if spec.join_track else (("A", ta), ("B", tb)))
    if why_layers is not None:
        entry["reason"] = why_layers
        return entry, None
    route = None
    if spec.join_track:
        # Issue #10486: join a track connected to the destination pad.  Without
        # a clearance-legal branch the ordinary pad route below is kept, and
        # a junction is reported only when one was selected.
        skipped: dict[str, str] = {}
        route = route_link_junction(
            pcb,
            net_number,
            spec.net,
            ta,
            tb,
            rules,
            endpoint_layer=spec.b.layer,
            allowed_layers=allowed,
            model=model,
            plane_corridor=corridor,
            failure=skipped,
        )
        if route is None:
            entry["join_track_skipped"] = skipped["reason"]
            if spec.b.layer is not None:
                tb, why_b = _resolve_end(pcb, spec.b, net_number, spec.net, origin)
                if tb is None:
                    entry["reason"] = why_b
                    return entry, None
            why_layers = _no_allowed_copper((("B", tb),))
            if why_layers is not None:
                entry["reason"] = why_layers
                return entry, None
        else:
            entry["junction"] = _junction_report(route.junction, origin)
    if route is None and spec.via_at is not None:
        site = (spec.via_at[0] - origin[0], spec.via_at[1] - origin[1])
        failure: dict[str, Any] = {}
        route = route_link_via(
            pcb,
            net_number,
            spec.net,
            ta,
            tb,
            site,
            rules,
            model=model,
            allowed_layers=allowed,
            plane_corridor=corridor,
            failure=failure,
        )
        if failure:
            entry.update(failure)
            return entry, None
    elif route is None:
        route = route_link(
            pcb,
            net_number,
            spec.net,
            ta,
            tb,
            rules,
            model=model,
            allowed_layers=allowed,
            plane_corridor=corridor,
        )
    if route is None:
        entry.update(
            explain_link_failure(
                pcb,
                net_number,
                ta,
                tb,
                rules,
                model=model,
                allowed_layers=allowed,
                plane_corridor=corridor,
            )
        )
        return entry, None
    entry["routable"] = True
    entry["length_mm"] = round(_route_length(route), 3)
    entry["vias"] = len(route.vias)
    entry["layers"] = sorted({layer for *_xy, layer in route.segments})
    return entry, route


def _drc_finding_counts(pcb_path: Path, opens: Counter[str] | None = None) -> Any:
    """Counter of ``(type, severity, items)`` DRC findings for ``pcb_path``.

    Runs kicad-cli on the pinned evidence toolchain (the caller holds
    :func:`evidence_toolchain`).  Raises ``RuntimeError`` when DRC cannot run.
    """
    import json
    import tempfile

    from kicad_tools.drc.report import load_native_connectivity_report

    from .kicad_toolchain import KiCadEnvironmentError, require_library_environment
    from .runner import run_drc

    with tempfile.TemporaryDirectory(prefix="kct-route-link-") as tmp:
        report = Path(tmp) / "drc.json"
        # Refill zones (in-memory; the board file is not saved) so a new via is
        # checked against fresh plane copper, matching the sign-off convention.
        result = run_drc(pcb_path, report, format="json", schematic_parity=False, refill_zones=True)
        if not result.success or not report.is_file():
            raise RuntimeError((result.stderr or "kicad-cli DRC failed").strip())
        data = json.loads(report.read_text())
        if opens is not None:
            for finding in load_native_connectivity_report(report).connectivity_items():
                if len(finding.nets) != 1:
                    raise ValueError("cannot identify net of a refilled-board missing connection")
                opens[finding.nets[0]] += 1
    try:
        require_library_environment(data, source=f"native DRC of {pcb_path.name}")
    except KiCadEnvironmentError as exc:
        raise RuntimeError(str(exc)) from exc
    counts: Any = Counter()
    for v in data.get("violations", []):
        if v.get("severity") not in ("error", "warning"):
            continue
        if v.get("type") == "unconnected_items":
            # Descriptions move with the ratsnest anchor. Corridor links check
            # saved plane islands and their terminal groups separately.
            continue
        items = sorted(str(i.get("description", "")) for i in v.get("items", []))
        counts[(v.get("type"), v.get("severity"), tuple(items))] += 1
    return counts


def _map_inputs(args: argparse.Namespace) -> dict[str, Any] | None:
    """``--voltage-map`` census inputs (voltage map, standard, pair bounds), or ``None``."""
    vm = getattr(args, "voltage_map", None)
    if not vm:
        return None
    import json

    from kicad_tools.creepage.engine import pair_bounds_from_dict, voltage_map_from_dict
    from kicad_tools.creepage.standards import get_standard

    raw = json.loads(Path(vm).read_text())
    voltage_map, edge_voltage = voltage_map_from_dict(raw)
    return {
        "voltage_map": voltage_map,
        "edge_voltage": edge_voltage,
        "pair_bounds": pair_bounds_from_dict(raw) or None,
        "standard_obj": get_standard(getattr(args, "creepage_standard", "iec60664")),
    }


def _hv_nets_for(pcb: Any, pcb_path: Path, args: argparse.Namespace) -> Any:
    from kicad_tools.creepage.engine import resolve_hv_nets

    net_class_map = None
    ncm = getattr(args, "net_class_map", None)
    if ncm:
        from kicad_tools.router.rules import net_class_map_from_path

        net_class_map = net_class_map_from_path(Path(ncm), pcb_path=pcb_path)
    net_class = getattr(args, "net_class", "HV") or "HV"
    mi = _map_inputs(args)
    if mi is None:
        return resolve_hv_nets(pcb, net_class, net_class_map)
    # Same membership rule as ``kct creepage --voltage-map`` (#4401).
    return resolve_hv_nets(
        pcb,
        net_class,
        net_class_map,
        voltage_map=mi["voltage_map"],
        edge_voltage=mi["edge_voltage"],
        census_threshold=getattr(args, "hv_threshold", 30.0),
    )


def _census_selected_nets(args: argparse.Namespace, pcb: Any) -> frozenset[str]:
    """Normalized names of the nets the per-link creepage gate's census audits.

    The omitted-net/cap fallback in :func:`_rules_for_link` must restore a
    missing floor only for pairs this selection actually audits (#9644): the
    census records rows per selected net, so a pair with neither net selected
    is never scored and must keep its ``--clearance``/authored floor.  Cached
    on ``args`` -- the map file and the board's net names/classes do not change
    within one run.
    """
    cached: frozenset[str] | None = getattr(args, "_census_selected", None)
    if cached is not None:
        return cached
    from kicad_tools.router.pairwise_clearance import _norm_net_key

    selected: frozenset[str] = frozenset()
    pcb_path = getattr(args, "pcb", None)
    if pcb_path:
        selected = frozenset(
            _norm_net_key(name) for name in _hv_nets_for(pcb, Path(pcb_path), args).values()
        )
    args._census_selected = selected
    return selected


def _gate_enabled(args: argparse.Namespace) -> bool:
    return getattr(args, "min", None) is not None or bool(getattr(args, "voltage_map", None))


def _census_mode(pcb: Any, pcb_path: Path, args: argparse.Namespace) -> str:
    """``skipped`` (no ``--min``/``--voltage-map``), ``vacuous`` (no HV nets) or ``checked``."""
    if not _gate_enabled(args):
        return "skipped"
    return "checked" if _hv_nets_for(pcb, pcb_path, args) else "vacuous"


def _census_failures(
    pcb_path: Path, args: argparse.Namespace
) -> dict[tuple[str, str, str, str], float] | None:
    """Failing creepage pairs, ``(net_a, net_b, kind, relationship) -> min creepage``.

    ``relationship`` is part of the key so a new board-level failure is not hidden by
    an already-failing same-footprint pair; the value lets the gate catch a pair that
    got worse.  ``None`` if no census is configured.

    With ``--voltage-map`` the requirement is derived per pair (as in
    ``kct creepage --voltage-map``) and attach-zone pairs whose copper outside
    the zone still clears are waived, so the gate agrees with the router (#8546).
    """
    if not _gate_enabled(args):
        return None
    from kicad_tools.creepage.engine import compute_creepage_census
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.load(str(pcb_path))
    net_class = getattr(args, "net_class", "HV") or "HV"
    hv_nets = _hv_nets_for(pcb, pcb_path, args)
    if not hv_nets:
        return {}
    min_mm = getattr(args, "min", None)
    mi = _map_inputs(args)
    extra: dict[str, Any] = {}
    if mi is not None:
        from kicad_tools.router.pairwise_clearance import build_attach_zones

        extra = {
            "standard": getattr(args, "creepage_standard", "iec60664"),
            "pollution_degree": getattr(args, "pollution_degree", 2),
            "material_group": getattr(args, "material_group", "IIIa"),
            "voltage_map": mi["voltage_map"],
            "standard_obj": mi["standard_obj"],
            "edge_voltage": mi["edge_voltage"],
            "attach_zones": build_attach_zones(pcb.footprints),
            "pair_bounds": mi["pair_bounds"],
        }
    report = compute_creepage_census(
        pcb,
        hv_nets,
        float(min_mm) if min_mm is not None else None,
        net_class=net_class,
        board=str(pcb_path),
        project_board=Path(getattr(args, "pcb", pcb_path)),
        order_thickness_mm=getattr(args, "order_thickness_mm", None),
        **extra,
    )
    failing: dict[tuple[str, str, str, str], float] = {}
    for p in report.pairs:
        if p.passed:
            continue
        if p.relationship == "attach_zone" and getattr(p, "residual_passed", False):
            continue  # waived: the copper outside the terminating footprint clears
        key = (p.net_a, p.net_b, p.kind, p.relationship)
        failing[key] = min(p.creepage_mm, failing.get(key, p.creepage_mm))
    return failing


def _new_census_failures(
    census: dict[tuple[str, str, str, str], float],
    base: dict[tuple[str, str, str, str], float],
) -> list[tuple[str, str, str, str]]:
    """Failing pairs absent from ``base``, or already failing and now worse."""
    return sorted(k for k, v in census.items() if k not in base or v < base[k] - 1e-6)


def _gate_state(
    pcb_path: Path, args: argparse.Namespace, *, opens: Counter[str] | None = None
) -> tuple[Any, dict[tuple[str, str, str, str], float] | None]:
    counts = (
        _drc_finding_counts(pcb_path) if opens is None else _drc_finding_counts(pcb_path, opens)
    )
    return counts, _census_failures(pcb_path, args)


def _refuse(as_json: bool, message: str) -> int:
    """Exit 2: the gate cannot run, so nothing is (or stays) written."""
    if as_json:
        emit_json({"command": "route-link", "ok": False, "refused": True, "error": message})
    else:
        print(f"route-link: REFUSED: {message}", file=sys.stderr)
    return 2


def _commit_links(
    args: argparse.Namespace,
    links: list[LinkSpec],
    pcb: Any,
    model: Any,
    rules: Any,
    origin: tuple[float, float],
    net_ids: dict[str, int],
    pcb_path: Path,
    out_path: Path,
    entries: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Commit ``links`` one at a time with a DRC + creepage gate per link.

    Returns ``(written path | None, refusal message | None)``.
    """
    created = out_path != pcb_path and not out_path.exists()
    has_corridor = any(spec.plane_corridor is not None for spec in links)
    previous = (
        out_path.read_bytes()
        if out_path != pcb_path
        and not created
        and not has_corridor
        and any(link.branch for link in links)
        else None
    )
    out_mode: int | None = None
    if has_corridor:
        # Publishing replaces the file, so check write access first and keep its mode.
        try:
            if created or not out_path.exists():
                out_mode = stat.S_IMODE(pcb_path.stat().st_mode)
            else:
                with out_path.resolve().open("r+b"):
                    pass
                out_mode = stat.S_IMODE(out_path.resolve().stat().st_mode)
        except OSError as exc:
            return None, f"cannot write {out_path}: {exc}"
    staged = _stage_project_files(pcb_path, out_path)
    with ExitStack() as stack:
        for f in staged:
            stack.callback(f.unlink, missing_ok=True)
        trial = None
        baseline = out_path
        if has_corridor:
            directory = stack.enter_context(
                TemporaryDirectory(prefix=".kct-plane-", dir=out_path.resolve().parent)
            )
            trial = Path(directory) / pcb_path.name
            _stage_project_files(pcb_path, trial)
            if out_path != pcb_path:
                # Keep the destination intact until a link passes all gates.
                baseline = Path(directory) / "baseline" / out_path.name
                baseline.parent.mkdir()
                # Both sides of the comparison use the input project's rules;
                # an output-side project file is never read or changed here.
                _stage_project_files(pcb_path, baseline)
        if baseline != pcb_path:
            baseline.write_bytes(pcb_path.read_bytes())
        written, refusal = _commit_links_gated(
            args,
            links,
            pcb,
            model,
            rules,
            origin,
            net_ids,
            pcb_path,
            out_path,
            entries,
            baseline,
            created and baseline == out_path,
            trial,
            out_mode,
        )
        if previous is not None and written is None:
            out_path.write_bytes(previous)
        return written, refusal


def _stage_project_files(pcb_path: Path, out_path: Path) -> list[Path]:
    """Copy ``.kicad_pro``/``.kicad_dru`` beside ``out_path`` for the gate DRC (#8650).

    kicad-cli reads project rules from the checked file's siblings; without
    them an ``-o`` elsewhere is checked against default rules.  Returns the
    files created (to be removed afterwards); existing files are left alone.
    """
    staged: list[Path] = []
    if out_path.with_suffix("") == pcb_path.with_suffix(""):
        return staged
    for suffix in (".kicad_pro", ".kicad_dru"):
        src, dst = pcb_path.with_suffix(suffix), out_path.with_suffix(suffix)
        if src.is_file() and not dst.exists():
            dst.write_bytes(src.read_bytes())
            staged.append(dst)
    table = pcb_path.parent / "fp-lib-table"
    target = out_path.parent / "fp-lib-table"
    if table.is_file() and not target.exists():
        project = str(pcb_path.resolve().parent)

        def absolute(match: re.Match[str]) -> str:
            raw = match["quoted"] if match["quoted"] is not None else match["bare"]
            uri = raw.replace("${KIPRJMOD}", project)
            if "${" not in uri and not uri.startswith("/") and not re.match(r"[A-Za-z]:", uri):
                uri = f"{project}/{uri}"
            return f'(uri "{uri}")'

        text = table.read_text(encoding="utf-8")
        # KiCad accepts the URI quoted or as a bare token.
        uri_value = r'\(uri\s+(?:"(?P<quoted>[^"]*)"|(?P<bare>[^\s()"]+))\s*\)'
        target.write_text(re.sub(uri_value, absolute, text), encoding="utf-8")
        staged.append(target)
    return staged


def _native_refill(path: Path) -> PCB:
    """Read only a verified native save, including its hole-aware fill polygons."""
    from kicad_tools.schema.pcb import PCB

    from .runner import _run_fill_zones_via_drc, find_kicad_cli

    cli = find_kicad_cli()
    if cli is None:
        raise RuntimeError("kicad-cli is required to verify the plane refill")
    result = _run_fill_zones_via_drc(path, None, cli, timeout=120)
    if not result.success or not result.refill_saved:
        raise RuntimeError(f"plane refill was not saved: {result.stderr}")
    return PCB.load(path)


def _verify_corridor_candidate(
    path: Path,
    before: PCB,
    route: LinkRoute,
    rules: LinkRouteRules,
    corridor: PlaneCorridor,
) -> tuple[PCB, float | None]:
    from kicad_tools.core.sexp_file import load_pcb, save_pcb
    from kicad_tools.router.plane_corridor import check_plane_refill
    from kicad_tools.sexp import SExp

    after = _native_refill(path)
    retained = None
    # Native removal can erase a severed lobe. Refill a separate copy keeping
    # all islands for the overlap test. Only the project-settings fill is published.
    zones = {z.uuid for z in before.zones if corridor.layer in z.filled_polygon_layers}
    if zones:
        doc = load_pcb(path)
        changed = False
        for zone in doc.find_all("zone"):
            uid, fill = zone.find("uuid"), zone.find("fill")
            if uid is None or uid.get_string(0) not in zones or fill is None:
                continue
            mode = fill.find("island_removal_mode")
            if mode is not None and mode.get_int(0) == 1:
                continue
            if mode is not None:
                fill.remove(mode)
            fill.append(SExp.list("island_removal_mode", 1))
            changed = True
        if changed:
            with TemporaryDirectory(dir=path.parent) as tmp:
                check = Path(tmp) / path.name
                _stage_project_files(path, check)
                save_pcb(doc, check)
                retained = _native_refill(check)
    return after, check_plane_refill(before, after, route, rules, corridor, retained)


def _refilled_routing_inputs(args: argparse.Namespace, pcb: Any) -> tuple:
    # A native save may renumber nets. Resolve the next search and its
    # clearance floors from the same board whose geometry it will write.
    from kicad_tools.router.link_router import _build_model

    return (
        _build_model(pcb),
        _rules_from_args(args, pcb),
        pcb.board_origin,
        {net.name: num for num, net in pcb.nets.items() if net.name},
    )


def _check_branch_candidate(
    path: Path,
    project_path: Path,
    link: LinkSpec,
    accepted: dict[str, _BranchSizing],
    before: Counter[str],
    after: Counter[str],
) -> tuple[str | None, str]:
    from kicad_tools.pcb.reinforcement_sidecar import load_wires_if_present
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.checker import DRCChecker

    # Ratsnest anchors can move after a refill. Compare counts by net.
    new_opens = after - before
    if new_opens:
        return "connectivity", "new refilled-board missing connections on " + ", ".join(new_opens)
    if link.branch and after[link.net] and after[link.net] >= before[link.net]:
        return "connectivity", (
            f"refilled board still has {after[link.net]} missing connection(s) on {link.net}"
        )

    # A later link on the same net may change a previously accepted path.
    branches = {name: b for name, b in accepted.items() if b.spec.net_name == link.net}
    if link.branch:
        branches[link.branch.spec.name] = link.branch
    if branches:
        relevant = list(branches.values())
        pcb = PCB.load(str(path))
        design = relevant[0].design_rules
        checker = DRCChecker(
            pcb,
            layers=len(pcb.copper_layers),
            copper_oz=design.outer_copper_oz or 1.0,
            copper_oz_outer=design.outer_copper_oz,
            copper_oz_inner=design.inner_copper_oz,
            strict_copper=False,
            current_path_specs=[b.spec for b in relevant],
            reinforcement_wires=load_wires_if_present(project_path),
            # Issue #10803: ``route-link`` sizes each link to the *nominal*
            # ``required_widths_for`` width, so this commit gate judges
            # nominal artwork width only -- a finished-width screen here
            # would reject every link it just sized. The finished-width
            # shortfall is the final ``kct check``'s finding to make.
            apply_trace_width_tolerance=False,
        )
        result = checker.check_path_ampacity()
        if result.error_count:
            return "path_ampacity", "; ".join(v.message for v in result.violations if v.is_error)
    return None, ""


def _commit_links_gated(
    args: argparse.Namespace,
    links: list[LinkSpec],
    pcb: Any,
    model: Any,
    rules: Any,
    origin: tuple[float, float],
    net_ids: dict[str, int],
    pcb_path: Path,
    out_path: Path,
    entries: list[dict[str, Any]],
    baseline: Path,
    created: bool,
    plane_trial: Path | None,
    out_mode: int | None = None,
) -> tuple[str | None, str | None]:
    from kicad_tools.router.link_router import (
        append_link_routes,
        collapse_link_route,
        route_clears_floors,
    )

    check_connectivity = any(link.branch is not None for link in links)

    def read_state(path: Path) -> tuple[Any, Any, Counter[str]]:
        opens: Counter[str] = Counter()
        state = (
            _gate_state(path, args, opens=opens) if check_connectivity else _gate_state(path, args)
        )
        return state[0], state[1], opens

    try:
        base_drc, base_census, base_opens = read_state(baseline)
    except Exception as exc:  # the gate cannot run: refuse, leave nothing behind
        if created:
            out_path.unlink(missing_ok=True)
        return None, f"cannot establish the DRC/creepage baseline: {exc}"

    n_committed = 0
    accepted = (pcb, model, rules, origin, net_ids)
    accepted_branches: dict[str, _BranchSizing] = {}
    for spec in links:
        pcb, model, rules, origin, net_ids = accepted
        path = baseline
        if spec.plane_corridor is not None:
            try:
                assert plane_trial is not None
                path = plane_trial
                path.write_bytes(baseline.read_bytes())
                pcb = _native_refill(path)
                model, rules, origin, net_ids = _refilled_routing_inputs(args, pcb)
            except Exception as exc:
                entries.append(
                    {
                        "link": spec.text,
                        "net": spec.net,
                        "routable": False,
                        "status": "unroutable",
                        "failed_check": "gate-error",
                        "reason": f"cannot establish plane baseline: {exc}",
                    }
                )
                continue
        entry, route = _route_one(args, pcb, model, rules, spec, origin, net_ids)
        entry["status"] = "unroutable"
        entry["failed_check"] = None
        entries.append(entry)
        if route is None:
            continue
        snapshot = path.read_bytes()
        failed: str | None = None
        reason = ""
        # Issue #8523: commit the collapsed geometry (collinear runs and grid
        # staircases merged); if the gate refuses it, retry the raw route so a
        # collapse can never cost a link that would otherwise commit.
        collapsed = collapse_link_route(route)
        # The collapse only sees geometry. Recheck the copper and drill rules
        # before native DRC, including --net-clearance which only kct knows.
        link_rules = _rules_for_link(args, pcb, rules, spec)
        if (
            link_rules.clearance_by_net
            or link_rules.board_rules is not None
            or link_rules.hole_rules is not None
            or spec.branch is not None
        ) and not route_clears_floors(collapsed, model, link_rules):
            collapsed = route
        candidates = [collapsed, route] if collapsed.segments != route.segments else [route]
        for candidate in candidates:
            failed, reason = None, ""
            path.write_bytes(snapshot)
            try:
                append_link_routes(path, [candidate], origin)
                if spec.plane_corridor is not None:
                    from kicad_tools.router.plane_corridor import PlaneCheckError

                    try:
                        refilled, gap = _verify_corridor_candidate(
                            path, pcb, candidate, link_rules, spec.plane_corridor
                        )
                    except PlaneCheckError as exc:
                        failed, reason = "plane-corridor", str(exc)
                        continue
                drc, census, opens = read_state(path)
                new_drc = drc - base_drc
                if new_drc:
                    failed = "drc"
                    reason = f"{sum(new_drc.values())} new DRC violation(s): " + ", ".join(
                        sorted({k[0] or "?" for k in new_drc})
                    )
                    detail = [
                        f"{k[0] or '?'}: " + "; ".join(k[2])
                        for k in sorted(new_drc, key=lambda k: (k[0] or "", k[2]))[:3]
                    ]
                    if detail:
                        reason += " [" + " | ".join(detail) + "]"
                elif census is not None and base_census is not None:
                    new_pairs = _new_census_failures(census, base_census)
                    if new_pairs:
                        failed = "creepage"
                        reason = (
                            f"{len(new_pairs)} new/worse failing creepage pair(s): "
                            + ", ".join(f"{a}/{b} ({rel})" for a, b, _k, rel in new_pairs)
                        )
                if failed is None and (spec.branch or accepted_branches):
                    failed, reason = _check_branch_candidate(
                        path, pcb_path, spec, accepted_branches, base_opens, opens
                    )
            except Exception as exc:
                failed = "gate-error"
                reason = f"gate could not run: {exc}"
            if failed is None:
                route = candidate
                break
        if failed is not None:
            # The board does not hold this link; it holds no junction of its own.
            entry.pop("junction", None)
            if path == baseline:
                path.write_bytes(snapshot)
            entry.update(routable=False, status="rolled-back", failed_check=failed, reason=reason)
            continue
        entry["status"] = "committed"
        base_drc, base_census, base_opens = drc, census, opens
        if spec.branch is not None:
            accepted_branches[spec.branch.spec.name] = spec.branch
        if spec.plane_corridor is not None:
            entry["min_plane_gap_mm"] = gap
            accepted = (refilled, *_refilled_routing_inputs(args, refilled))
        else:
            _commit_to_model(model, route, net_ids[spec.net], origin)
        if path != out_path:
            destination = out_path.resolve()
            # Stage beside the resolved destination: a symlink may cross filesystems.
            with TemporaryDirectory(prefix=".publish-", dir=destination.parent) as directory:
                staging = Path(directory) / destination.name
                shutil.copyfile(path, staging)
                if out_mode is not None:
                    staging.chmod(out_mode)
                os.replace(staging, destination)
            if baseline != out_path and path != baseline:
                # The next link must start from the accepted board; sidecars stay.
                baseline.write_bytes(destination.read_bytes())
        if plane_trial is None:
            baseline = out_path
        n_committed += 1
    if not n_committed and created:
        out_path.unlink(missing_ok=True)  # nothing committed: leave no unchanged copy
    return (str(out_path) if n_committed else None), None


def run_route_link_command(args: argparse.Namespace) -> int:
    """Entry point for ``kct route-link``.

    Exit 1 if any link is unroutable or rolled back; 2 if the gate cannot run.
    """
    as_json = args.format == FORMAT_JSON
    links: list[LinkSpec] = list(getattr(args, "links", None) or [])

    def fail(message: str) -> int:
        if as_json:
            emit_json({"command": "route-link", "ok": False, "error": message})
        else:
            print(f"route-link: {message}", file=sys.stderr)
        return 1

    if not links:
        return fail("at least one --link is required")
    pcb_path = Path(args.pcb)
    if not pcb_path.is_file():
        return fail(f"board not found: {pcb_path}")

    try:
        with stdout_to_stderr_when(as_json):
            from kicad_tools.router.link_router import _build_model
            from kicad_tools.schema.pcb import PCB

            pcb = PCB.load(str(pcb_path))
            origin = pcb.board_origin
            from .route_cmd import _preload_voltage_map

            if _preload_voltage_map(args) != 0:
                return 1
            if any(link.current_path is not None for link in links):
                _resolve_branches(args, pcb, links)
            rules = _rules_from_args(args, pcb)
            for spec in links:  # validate link-scoped --net-clearance up front
                _rules_for_link(args, pcb, rules, spec)
    except LinkSpecError as exc:
        return fail(str(exc))

    with stdout_to_stderr_when(as_json):
        model = _build_model(pcb)
        net_ids = {net.name: num for num, net in pcb.nets.items() if net.name}

        census_mode = _census_mode(pcb, pcb_path, args)
        entries: list[dict[str, Any]] = []
        written: str | None = None
        refused: str | None = None
        if args.probe:
            for spec in links:
                entry, route = _route_one(args, pcb, model, rules, spec, origin, net_ids)
                entry["status"] = "probed"
                entry["failed_check"] = None
                entries.append(entry)
                if route is not None:
                    # Later probes must see this copper.
                    _commit_to_model(model, route, net_ids[spec.net], origin)
        else:
            from .kicad_toolchain import KiCadEnvironmentError, evidence_toolchain

            out_path = Path(args.output) if args.output else pcb_path
            try:
                with evidence_toolchain(
                    mounts=[out_path.resolve().parent, pcb_path.resolve().parent]
                ):
                    written, refused = _commit_links(
                        args, links, pcb, model, rules, origin, net_ids, pcb_path, out_path, entries
                    )
            except KiCadEnvironmentError as exc:
                refused = f"KiCad environment (Issue #6962): {exc}"

    if refused is not None:
        return _refuse(as_json, refused)

    ok = all(e["routable"] and e["status"] != "rolled-back" for e in entries)
    if as_json:
        emit_json(
            {
                "command": "route-link",
                "ok": ok,
                "probe": bool(args.probe),
                "written": written,
                "census": census_mode,
                "links": entries,
            }
        )
    else:
        for e in entries:
            if e["status"] == "rolled-back":
                print(f"  ROLLED BACK: {e['link']}: failed {e['failed_check']}: {e['reason']}")
            elif e["routable"]:
                verb = "routable" if args.probe else "committed"
                print(
                    f"  {verb}: {e['link']}  {e['length_mm']:.3f} mm, {e['vias']} via(s), "
                    f"layers {','.join(e['layers'])}"
                    + (
                        f", refilled plane gap {e['min_plane_gap_mm']:.6f} mm"
                        if e.get("min_plane_gap_mm") is not None
                        else ""
                    )
                )
                if "current_path" in e:
                    sizes = ", ".join(
                        f"{layer} {e['widths_mm'][layer]:.2f} mm" for layer in e["layers"]
                    )
                    print(f"    {e['current_path']}: {sizes}")
                if "junction" in e:
                    j = e["junction"]
                    print(f"    junction: {j['x']:g},{j['y']:g} on {j['layer']}")
            else:
                print(f"  UNROUTABLE: {e['link']}: {e['reason']}")
                b = e.get("blocker")
                if b:
                    print(
                        f"    nearest foreign item: {b['kind']} on net {b['net']} ({b['layer']}), "
                        f"{b['distance_mm']:.3f} mm from the straight line; needs "
                        f">= {b['required_mm']:.3f} mm"
                    )
            if "join_track_skipped" in e:
                print(f"    --join-track skipped: {e['join_track_skipped']}")
        if not args.probe:
            print(f"route-link: creepage census: {census_mode}")
        if written:
            print(
                f"route-link: wrote {sum(e['status'] == 'committed' for e in entries)} link(s) to {written}"
            )
        elif args.probe:
            print("route-link: probe only; board not written")
    return 0 if ok else 1
