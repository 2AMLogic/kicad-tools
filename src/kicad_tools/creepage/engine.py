"""Creepage / clearance census engine (Issue #4327, phase 1 MVP).

Clearance vs creepage
---------------------

* **Clearance** is the shortest straight-line, through-air gap between two
  conductors -- exactly what ``kct check``'s clearance rule already measures.
* **Creepage** is the shortest path *along the board surface* between two
  conductors.  A milled slot/cutout in ``Edge.Cuts`` lying between the two
  conductors **lengthens** that path (the surface route must detour around
  the slot), so ``creepage >= clearance``.  IEC 60664-1 / 62368-1 govern
  creepage for HV, so the two values are reported distinctly.

This module reuses the existing shapely copper primitives rather than
reinventing them:

* trace segments -> :func:`kicad_tools.geometry.copper.segment_copper_polygon`
* pads           -> :func:`kicad_tools.validate.rules.clearance._pad_polygon`
  (true roundrect/oval outline in board coordinates)
* vias           -> a circular disc of the via's copper radius
* zone fills     -> :meth:`ConnectivityValidator._fill_solid_region`

and derives slot/cutout obstacles from the ``Edge.Cuts`` outline
(:meth:`PCB.get_board_outline_segments`).

The MVP surface-path model is an honest approximation: if the straight
nearest-points segment between two conductors does NOT cross an interior
Edge.Cuts cutout, ``creepage == clearance``; if it DOES, a visibility graph
over the intervening slot polygons' vertices yields the shortest detour
around them.
"""

from __future__ import annotations

import heapq
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from kicad_tools._shapely import has_shapely, require_shapely
from kicad_tools.creepage.standards import (
    DEFAULT_DIMENSION_X_MM,
    DEFAULT_INSULATION,
    StandardLookupError,
    dimension_x_mm,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kicad_tools.creepage.package_leads import AssemblyClearanceReport
    from kicad_tools.creepage.standards import CreepageStandard
    from kicad_tools.router.rules import NetClassRouting
    from kicad_tools.schema.pcb import PCB


# Banner attached to every selected-pair diagnostic (#10342), in both formats.
SELECTED_PAIR_NOTICE = (
    "LIMITED DIAGNOSTIC: only the explicitly requested net pairs were measured. "
    "This is NOT a complete creepage census and is not release evidence; run "
    "`kct creepage` without --pair (or kct audit / kct readiness) for the full board."
)

# Sentinel used as the "net B" name for HV-vs-board-edge pairs.
BOARD_EDGE_LABEL = "<board edge>"

# Geometry epsilons (mm).  Well below any manufacturing precision but above
# IEEE-754 noise for the coordinate space we operate in.
_EPS = 1e-9
_INTERIOR_SHRINK = 1e-6  # shrink a slot before the "crosses interior" test
_BRIDGE_QUAD_SEGS = 16  # arc resolution of the dimension-X opening (round joins)
_SEED_BATCH_CANDIDATES = 32_768  # target chunk size for copper-to-slot rays
# A pair is a PASS when creepage >= min within this tolerance (mm).  Mirrors
# the spirit of DRC_TOLERANCE -- a sub-micron shortfall is not a real defect.
# Deliberately still 1e-4 (not the #9619 checker band): the probe measured
# kicad-cli copper *clearance*; creepage is an IEC 60664-1 voltage-map
# requirement the probe never covered, and HV/creepage is never looser than
# the standard requires.
_PASS_TOLERANCE = 1e-4

# Per-net voltage model (#4371): two conductors whose mapped potentials differ
# by less than this (volts) are treated as the SAME node -> required creepage
# 0.0 (trivial PASS), short-circuiting the standard-table lookup.  The IEC
# creepage tables start at 50 V and ``_step_up_index`` raises for ``V <= 0``, so
# a same-potential pair (``dv == 0``) must never reach the lookup.
_ZERO_DV_EPS = 1e-6

# Board thickness assumed for cross-face bore/edge paths (#9704) when the
# board declares no stackup strata.  1.6 mm is the default 2-layer FR4 board.
_DEFAULT_BOARD_THICKNESS_MM = 1.6


def _norm_net_key(name: str) -> str:
    """Normalise a net name for voltage-map lookup (drop one leading ``/``).

    KiCad emits hierarchical net names with a leading ``/`` (``/AC_LINE``);
    hand-authored voltage maps may or may not include it.  Stripping a single
    leading slash on both sides makes the lookup robust to either convention.
    """
    return name[1:] if name.startswith("/") else name


# Reserved voltage-map key (#4371): the board-edge / earth reference potential.
_EDGE_VOLTAGE_KEY = "_edge_voltage"

# Range-object keys for a swinging-node interval entry (#4411).
_RANGE_MIN_KEY = "min"
_RANGE_MAX_KEY = "max"


class VoltageInterval(NamedTuple):
    """A net's mapped potential as a closed interval ``[lo, hi]`` (volts) (#4411).

    A single static value ``v`` cannot represent a switching node that *swings*
    over a range (a common-source net that rides ``-170..+90 V`` every mains
    cycle in normal operation).  Each mapped net therefore becomes a closed
    interval:

    * a scalar ``v`` -> the degenerate interval ``(v, v)`` (byte-identical to the
      pre-#4411 scalar model);
    * a ``{"min": v0, "max": v1}`` object -> ``(min(v0, v1), max(v0, v1))``.

    Endpoints are worst-case DC-equivalent magnitudes about a common reference
    (see the census docstring); AC phase relationships are NOT modelled.
    """

    lo: float
    hi: float

    @property
    def is_degenerate(self) -> bool:
        """``True`` when ``lo == hi`` (equivalent to a scalar voltage)."""
        return self.lo == self.hi


def _as_interval(value: Any) -> VoltageInterval:
    """Normalise a voltage-map value to a :class:`VoltageInterval`.

    Accepts an already-parsed interval (pass-through) or a bare scalar (a
    degenerate ``(v, v)`` interval).  This lets the census / HV-union consumers
    be called with either the interval-typed map from
    :func:`voltage_map_from_dict` or a plain ``{net: volts}`` scalar map without
    a separate parse step -- a scalar is exactly its degenerate interval.
    """
    if isinstance(value, VoltageInterval):
        return value
    return VoltageInterval(float(value), float(value))


def voltage_map_from_dict(data: Any) -> tuple[dict[str, VoltageInterval], float]:
    """Parse a per-net voltage map sidecar (#4371, ranges added #4411).

    ``data`` maps net names to their **working potential relative to a common
    reference** (volts).  Each entry is EITHER a scalar (a single static
    potential) OR a ``{"min": v0, "max": v1}`` object describing a swinging
    node's excursion, e.g.
    ``{"/AC_LINE": 150, "/AC_NEUTRAL": 0, "/SRC_NEG": {"min": -170, "max": 90}}``.
    Every net becomes a closed :class:`VoltageInterval`; a scalar is the
    degenerate interval ``(v, v)`` and a range is normalised to
    ``(min, max)`` (author order is irrelevant).

    Keys starting with ``_`` are reserved for in-band metadata and are NOT
    treated as nets (mirrors
    :func:`kicad_tools.router.rules.net_class_map_from_dict`).  The one
    recognised reserved key is ``_edge_voltage`` -- the board-edge / earth
    reference potential (default ``0.0`` V).  ``_edge_voltage`` stays a *scalar*
    (earth is a fixed reference, not a swing); a range object there is rejected.

    Returns ``(voltages, edge_voltage)``.

    Raises:
        TypeError: if ``data`` is not a dict.
        ValueError: if any net voltage endpoint (or ``_edge_voltage``) is not a
            finite real number, or a range object is malformed.
    """
    if not isinstance(data, dict):
        raise TypeError(f"voltage_map_from_dict expects a dict, got {type(data).__name__}")
    voltages: dict[str, VoltageInterval] = {}
    edge_voltage = 0.0
    for key, value in data.items():
        if isinstance(key, str) and key.startswith("_"):
            if key == _EDGE_VOLTAGE_KEY:
                edge_voltage = _coerce_voltage(key, value)  # scalar-only reference
            continue  # other _-prefixed keys are documentation (_comment, ...)
        voltages[str(key)] = _coerce_interval(key, value)
    return voltages, edge_voltage


# Reserved voltage-map key (#8043): device-bounded pair |ΔV| caps.
_PAIR_BOUNDS_KEY = "_pair_bounds"


def board_net_key(pcb: PCB) -> Callable[[str], str]:
    """Resolve exact board names first, then unique leading-slash aliases."""
    names = {net.name for net in pcb.nets.values() if net.number and net.name}
    aliases: dict[str, list[str]] = {}
    for name in names:
        aliases.setdefault(_norm_net_key(name), []).append(name)

    def resolve(name: str) -> str:
        if name in names:
            return name
        candidates = aliases.get(_norm_net_key(name), [])
        return candidates[0] if len(candidates) == 1 else name

    return resolve


def pair_bounds_from_dict(
    data: Any, *, net_key: Callable[[str], str] = _norm_net_key
) -> dict[frozenset[str], tuple[float, str]]:
    """Parse the reserved ``_pair_bounds`` list of a voltage map (#8043).

    Each entry is ``{"nets": [a, b], "max_dv": volts, "why": "reason"}`` and
    caps the pairwise |ΔV| of nets ``a``/``b`` at ``max_dv`` (a device rating
    such as a MOSFET V_DS keeps two correlated nodes closer than their
    independent worst-case intervals suggest).  A bound can only LOWER a
    pair's ΔV, never raise it.  Transitive pairs are the author's to declare.

    Returns ``{frozenset({norm_a, norm_b}): (max_dv, why)}`` keyed by the
    ``net_key``-normalised, unordered pair.  A map without the key
    yields ``{}``.

    Raises:
        TypeError: if ``data`` is not a dict.
        ValueError: on a malformed list/entry, a non-finite or negative
            ``max_dv`` (bool rejected), a missing/empty ``why``, or a pair
            declared twice.
    """
    if not isinstance(data, dict):
        raise TypeError(f"pair_bounds_from_dict expects a dict, got {type(data).__name__}")
    raw = data.get(_PAIR_BOUNDS_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise ValueError(f"{_PAIR_BOUNDS_KEY} must be a list, got {type(raw).__name__}")
    out: dict[frozenset[str], tuple[float, str]] = {}
    for i, entry in enumerate(raw):
        where = f"{_PAIR_BOUNDS_KEY}[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object, got {type(entry).__name__}")
        nets = entry.get("nets")
        if (
            not isinstance(nets, list)
            or len(nets) != 2
            or not all(isinstance(n, str) and n for n in nets)
        ):
            raise ValueError(f"{where}.nets must be a list of exactly two net names")
        a, b = net_key(nets[0]), net_key(nets[1])
        if a == b:
            raise ValueError(f"{where}.nets must name two distinct nets, got {nets[0]!r} twice")
        max_dv = _coerce_voltage(f"{where}.max_dv", entry.get("max_dv"))
        if max_dv < 0:
            raise ValueError(f"{where}.max_dv must be >= 0, got {max_dv!r}")
        why = entry.get("why")
        if not isinstance(why, str) or not why.strip():
            raise ValueError(f"{where}.why is required (the reason makes the bound reviewable)")
        key = frozenset((a, b))
        if key in out:
            raise ValueError(f"{where} duplicates the bound for pair {sorted(key)!r}")
        out[key] = (max_dv, why.strip())
    return out


def pair_bounds_unmapped_nets(
    bounds: Mapping[frozenset[str], tuple[float, str]],
    voltage_nets: Iterable[str],
    *,
    net_key: Callable[[str], str] = _norm_net_key,
) -> list[str]:
    """Return sorted net names in *bounds* absent from the voltage map (typo guard)."""
    mapped = {net_key(n) for n in voltage_nets}
    return sorted({n for pair in bounds for n in pair} - mapped)


def merge_voltage_scenarios(
    maps: Sequence[Any],
    *,
    names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Merge per-scenario voltage maps into one envelope map (#9582).

    A board whose nets take different potentials per operating scenario (a line
    node that swings against opposite-polarity banks in forward vs. reverse
    mode) needs one ``--voltage-map`` per scenario; every consumer takes only
    one map.  Instead of hand-writing an envelope — per-net ``{min, max}``
    ranges plus one ``_pair_bounds`` entry per varying-net pair — author the
    per-scenario maps and merge them:

    ``merge_voltage_scenarios([forward, reverse])`` -> a single envelope map in
    the ordinary ``--voltage-map`` format, accepted unchanged by the
    interval-aware consumers (``kct creepage``, ``kct audit``,
    ``kct repair-creepage``, ``kct route-link``):

    * each net becomes the span of its per-scenario intervals: ``{"min": lo,
      "max": hi}`` over the scenarios, emitted as a plain scalar when every
      scenario agrees (byte-identical to a hand-authored static entry);
    * for every net pair whose *envelope* |ΔV| (the
      ``max(|a.hi - b.lo|, |b.hi - a.lo|)`` interval worst case) exceeds the
      pair's worst |ΔV| within any single scenario, a generated
      ``_pair_bounds`` entry caps the pair back to that worst per-scenario
      difference.  The envelopes of scenario-correlated nets (a bank that
      moves with the line, two nets always at the same potential) overstate
      their real difference; the bounds restore exactly the issue's "worst
      difference across the maps".  ``max_dv: 0`` is how "always the same
      potential" is stated (#9582);
    * ``_edge_voltage`` is carried through; the scenarios must agree on it
      (there is no silent choice) or :exc:`ValueError` is raised.

    Net names are emitted normalised (one leading ``/`` stripped, via
    :func:`_norm_net_key`), and the union of the scenarios' nets is keyed the
    same way the consumers look nets up.

    Args:
        maps: two or more raw scenario maps (as decoded from the JSON sidecar
            files).  Each is parsed through :func:`voltage_map_from_dict`, so
            scalars, ``{min, max}`` ranges and the reserved ``_edge_voltage``
            key all work per scenario.
        names: optional per-scenario names (e.g. the source file paths) quoted
            in generated ``why`` strings; defaults to ``scenario 1 .. N``.

    Returns:
        The merged envelope map dict (JSON-serialisable).

    Raises:
        TypeError: if a scenario is not a dict.
        ValueError: if fewer than two maps are given, ``names`` length
            mismatches, a scenario carries ``_pair_bounds`` (merge takes raw
            scenario maps; add device-bounded caps to the merged output by
            hand if needed), one scenario spells a single net two ways that
            normalise together (``/VCC`` and ``VCC``; there is no silent
            last-wins -- keep one spelling per net per scenario, issue #9665),
            the scenarios disagree on ``_edge_voltage``, or a scenario is
            malformed.

    Note:
        A net present in only one scenario is treated as 0 V in the others --
        the same "unmapped nets default to 0 V" rule every consumer applies --
        so its envelope spans 0 V and its present-scenario potential.

        The signed-collapse route consumers -- ``kct route`` / ``kct pcb`` via
        :func:`kicad_tools.router.pairwise_clearance.load_signed_voltage_map` --
        reduce each net's interval to its largest-magnitude endpoint (#4411),
        so a pair whose census |dV| rests on interval differencing (a
        sign-flipping net against its opposite bank) can score *below* this
        envelope, down to 0 V and out of the route widening matrix.  Use the
        merged map with the interval-aware census/audit gate and drive
        route-time spacing per scenario; detect the affected pairs with
        :func:`kicad_tools.router.pairwise_clearance.route_understated_pairs`
        (``kct voltage-map-merge`` warns on stderr when its output has any).
    """
    if len(maps) < 2:
        raise ValueError("merge_voltage_scenarios expects at least two scenario maps")
    if names is None:
        names = [f"scenario {i + 1}" for i in range(len(maps))]
    if len(names) != len(maps):
        raise ValueError(f"names ({len(names)}) must be one per scenario map ({len(maps)})")
    for i, m in enumerate(maps):
        if not isinstance(m, dict):
            raise TypeError(f"scenario {names[i]!r} must be a dict, got {type(m).__name__}")
        if _PAIR_BOUNDS_KEY in m:
            raise ValueError(
                f"scenario {names[i]!r} carries {_PAIR_BOUNDS_KEY}; merge takes raw "
                "scenario maps only (declare device bounds on the merged output by hand)"
            )

    parsed = [voltage_map_from_dict(m) for m in maps]
    edges = {edge for _, edge in parsed}
    if len(edges) > 1:
        detail = ", ".join(f"{names[i]}: {edge:g} V" for i, (_, edge) in enumerate(parsed))
        raise ValueError(f"scenarios disagree on _edge_voltage (no silent choice): {detail}")
    edge_voltage = edges.pop()

    # Effective per-scenario intervals keyed by the normalised net name; a net
    # absent from a scenario sits at that scenario's 0 V default.  Two distinct
    # authored spellings that normalise onto one key inside a single scenario
    # would otherwise silently drop one declared potential (last one wins,
    # issue #9665), so the collision is refused loudly -- the lookup of
    # first-seen spellings is reset per scenario.
    zero = VoltageInterval(0.0, 0.0)
    eff: list[dict[str, VoltageInterval]] = []
    for i, (intervals, _) in enumerate(parsed):
        first_seen: dict[str, str] = {}
        e: dict[str, VoltageInterval] = {}
        for net, iv in intervals.items():
            key = _norm_net_key(net)
            if key in first_seen:
                raise ValueError(
                    f"scenario {names[i]!r} spells one net two ways: {first_seen[key]!r} "
                    f"and {net!r} both normalise to {key!r}; keep one spelling per net "
                    "within a scenario (declare differing potentials in separate scenarios)"
                )
            first_seen[key] = net
            e[key] = iv
        eff.append(e)
    all_nets: set[str] = set()
    for e in eff:
        all_nets.update(e)
    net_list = sorted(all_nets)
    n = len(eff)

    # Envelope interval per net across the scenarios.
    env = {
        net: VoltageInterval(
            min(eff[s].get(net, zero).lo for s in range(n)),
            max(eff[s].get(net, zero).hi for s in range(n)),
        )
        for net in net_list
    }

    out: dict[str, Any] = {}
    for net in net_list:
        lo, hi = env[net]
        out[net] = lo if lo == hi else {_RANGE_MIN_KEY: lo, _RANGE_MAX_KEY: hi}
    out[_EDGE_VOLTAGE_KEY] = edge_voltage

    bounds: list[dict[str, Any]] = []
    for i in range(len(net_list)):
        for j in range(i + 1, len(net_list)):
            a, b = net_list[i], net_list[j]
            ea, eb = env[a], env[b]
            env_dv = max(abs(ea.hi - eb.lo), abs(eb.hi - ea.lo))
            scen_dv = max(
                max(
                    abs(eff[s].get(a, zero).hi - eff[s].get(b, zero).lo),
                    abs(eff[s].get(b, zero).hi - eff[s].get(a, zero).lo),
                )
                for s in range(n)
            )
            if env_dv > scen_dv:
                bounds.append(
                    {
                        "nets": [a, b],
                        "max_dv": scen_dv,
                        "why": (
                            f"scenario envelope over {n} scenarios "
                            f"({', '.join(str(x) for x in names)}): nets are "
                            "scenario-correlated; capped to the worst per-scenario |dV|"
                        ),
                    }
                )
    if bounds:
        out[_PAIR_BOUNDS_KEY] = bounds
    return out


def _coerce_interval(key: Any, value: Any) -> VoltageInterval:
    """Coerce a voltage-map value to a :class:`VoltageInterval` or raise.

    A scalar becomes the degenerate interval ``(v, v)``; a
    ``{"min": v0, "max": v1}`` object is normalised to ``(min, max)``.  Both
    endpoints go through the existing :func:`_coerce_voltage` finite/real/no-bool
    checks.  A malformed range object (missing a key, carrying extra keys, or a
    non-numeric endpoint) raises ``ValueError`` in the same style as the scalar
    message.
    """
    if isinstance(value, dict):
        if set(value) != {_RANGE_MIN_KEY, _RANGE_MAX_KEY}:
            raise ValueError(
                f"voltage-map range entry for {key!r} must be an object with exactly "
                f"'min' and 'max' keys, got keys {sorted(value)!r}"
            )
        lo = _coerce_voltage(f"{key}.min", value[_RANGE_MIN_KEY])
        hi = _coerce_voltage(f"{key}.max", value[_RANGE_MAX_KEY])
        return VoltageInterval(min(lo, hi), max(lo, hi))
    v = _coerce_voltage(key, value)
    return VoltageInterval(v, v)


def _coerce_voltage(key: Any, value: Any) -> float:
    """Coerce a voltage-map value to a finite float or raise ``ValueError``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"voltage-map entry for {key!r} must be a number (volts), got {type(value).__name__}"
        )
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"voltage-map entry for {key!r} must be finite, got {value!r}")
    return v


# IEC 60664-1 SELV boundary: below ~50 V RMS a design is not a mains/HV
# safety concern.  A working-voltage argument at or above this threshold is a
# strong signal that the operator IS analysing a mains/HV insulation path, so
# a census that resolves ZERO HV nets at such a voltage is a vacuity red flag
# (issue #4354) rather than an inert "nothing to audit" -- the same contract as
# the LVS zero-bound-pad guard (#4011).
SELV_WORKING_VOLTAGE_V = 50.0

# Strong mains/HV net-name signals (case-insensitive, whole-token boundaries so
# substrings like ONLINE / REMAINS / GND do NOT trip).  Used both to broaden the
# HV name-pattern fallback (the ``NetClass`` enum deliberately has no HV member,
# so :func:`classify_from_name` can never return ``"HV"``) and to power the
# vacuity guard (issue #4354).  Net names frequently carry a leading ``/``
# (hierarchical sheet path), so ``/`` is an accepted token boundary.
MAINS_NAME_RE = re.compile(
    r"(?:^|[_/])"
    r"(?:"
    r"AC[_-]?LINE|AC[_-]?NEUT(?:RAL)?|L[_-]?LINE|N[_-]?LINE|"
    r"LIVE|NEUTRAL|MAINS|FUSED(?:_[A-Z0-9]+)?|HV[_A-Z0-9]*"
    r")"
    r"(?:$|[_/])",
    re.IGNORECASE,
)


def is_mains_suspect_name(name: str | None) -> bool:
    """True when ``name`` carries a strong mains/HV signal (see MAINS_NAME_RE)."""
    return bool(name) and MAINS_NAME_RE.search(name) is not None  # type: ignore[arg-type]


#: Reserved top-level key of a board's net-class-map sidecar (issue #8278):
#: ``{"non_hv_nets": {"<net>": "<reason>", ...}}`` explicitly declares
#: mains-*named* nets that are NOT mains/HV on this board (e.g. a 12-24 V
#: ``FUSED`` rail).  It only exempts those nets from the name-based vacuity
#: guard (issue #4354); it never removes a net that resolves to the HV group
#: by class map or voltage, and every exemption is reported.
NON_HV_NETS_KEY = "non_hv_nets"


def non_hv_nets_from_dict(data: Any) -> dict[str, str]:
    """Parse the ``non_hv_nets`` block of a net-class-map sidecar.

    Returns ``{net_name: reason}`` (empty when the block is absent).  Raises
    :class:`ValueError` when the block is malformed: it must be an object
    whose keys are net names and whose values are non-empty reason strings,
    so a declaration can never be made without saying why.
    """
    if not isinstance(data, dict) or NON_HV_NETS_KEY not in data:
        return {}
    block = data[NON_HV_NETS_KEY]
    if not isinstance(block, dict) or not block:
        raise ValueError(f"{NON_HV_NETS_KEY} must be a non-empty object of net name -> reason")
    out: dict[str, str] = {}
    for name, reason in block.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{NON_HV_NETS_KEY}: net names must be non-empty strings")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"{NON_HV_NETS_KEY}: {name!r} needs a non-empty reason string "
                "(why this mains-named net is not mains/HV)"
            )
        out[name] = reason.strip()
    return out


def non_hv_nets_from_path(path: str | Path) -> dict[str, str]:
    """:func:`non_hv_nets_from_dict` for a net-class-map JSON file."""
    import json

    return non_hv_nets_from_dict(json.loads(Path(path).read_text()))


def load_voltage_sidecar(path: str | Path) -> dict[Any, Any]:
    """Read a ``--voltage-map`` JSON sidecar and require a top-level object (#9755).

    Shared read + object-check preamble of every voltage-map file loader
    (:func:`kicad_tools.placement.hv_domains.load_voltage_map` and the
    ``kicad_tools.router.pairwise_clearance`` ``load_*`` family), so the
    non-object error contract lives in exactly one place.  Parsing stays with
    the callers (:func:`voltage_map_from_dict` /
    :func:`pair_bounds_from_dict`).

    Returns the raw decoded object.

    Raises:
        ValueError: if the file's top level is not a JSON object
            (:func:`voltage_map_from_dict` itself raises :class:`TypeError`
            for a non-dict; the file loaders keep the historical
            :class:`ValueError` their CLI callers catch).
    """
    import json

    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"voltage map must be a JSON object, got {type(raw).__name__}")
    return raw


def mains_suspect_nets(pcb: PCB) -> list[str]:
    """Sorted board net names that strongly imply a mains/HV conductor.

    Powers the issue #4354 vacuity guard: when HV-net *resolution* returns
    empty but the board clearly carries mains-named copper, the creepage census
    must NOT silently pass -- the operator most likely just needs a
    ``--net-class-map`` (or ``--net-class``) that actually names the HV group.
    """
    return sorted(
        n.name
        for n in pcb.nets.values()
        if n.number != 0 and n.name and MAINS_NAME_RE.search(n.name)
    )


# ---------------------------------------------------------------------------
# Scoped per-pad-pair exceptions (Issue #10317)
# ---------------------------------------------------------------------------

#: Top-level key of the ``--exceptions`` sidecar: an ``"exceptions"`` list.
EXCEPTIONS_KEY = "exceptions"

#: The two metrics a scoped exception can waive (#10317).
_EXCEPTION_METRICS = ("creepage", "clearance")


class CreepageExceptionError(ValueError):
    """A scoped exception failed validation against the board (#10317).

    Raised by :func:`compute_creepage_census` when an exception's selector
    (footprint reference, pad numbers, nets) does not resolve unambiguously --
    an invalid or ambiguous selector can never waive a finding, so it fails
    the run loudly instead.
    """


@dataclass(frozen=True)
class CreepageException:
    """One reviewed per-pad-pair creepage/clearance exception (#10317).

    The operator's reviewed component-bound waiver: a single footprint, one
    unordered pair of its pad numbers, one metric, and the reason a reviewer
    accepted the shortfall.  ``pads`` is stored sorted, so ``[1, 2]`` and
    ``[2, 1]`` are the same exception.  Structural validation (fields present
    and well-formed) happens in :func:`creepage_exceptions_from_dict`; board
    validation (the selector resolves, the two pads sit on two different
    nets) happens in the census via :exc:`CreepageExceptionError`.
    """

    footprint: str
    pads: tuple[str, str]
    metric: str
    reason: str


def creepage_exceptions_from_dict(data: Any) -> list[CreepageException]:
    """Parse the ``--exceptions`` sidecar of ``kct creepage`` (#10317).

    ``data`` is the decoded JSON object of the exception file:

    .. code-block:: json

        {"exceptions": [{"footprint": "R1", "pads": [1, 2],
                         "metric": "creepage", "reason": "..."}]}

    Each entry needs exactly the four keys ``footprint`` (a non-empty
    reference), ``pads`` (a two-element list of pad numbers -- integers are
    canonicalised to the pad's string number, so ``1`` and ``"1"`` match the
    same pad; order is irrelevant), ``metric`` (``"creepage"`` or
    ``"clearance"``) and ``reason`` (non-blank).  ``_``-prefixed top-level
    keys (e.g. ``_comment``) are ignored, matching the voltage-map sidecar
    convention; any other top-level key is rejected so a typo cannot silently
    drop the whole file.

    Returns one :class:`CreepageException` per entry.

    Raises:
        TypeError: if ``data`` is not a dict.
        ValueError: on a malformed entry, a duplicate
            ``(footprint, pads, metric)`` declaration, or an empty list.
    """
    if not isinstance(data, dict):
        raise TypeError(f"creepage-exceptions file must be an object, got {type(data).__name__}")
    for key in data:
        if key != EXCEPTIONS_KEY and not (isinstance(key, str) and key.startswith("_")):
            raise ValueError(
                f"creepage-exceptions file: unrecognized top-level key {key!r} "
                f"(expected {EXCEPTIONS_KEY!r})"
            )
    raw = data.get(EXCEPTIONS_KEY)
    if raw is None:
        raise ValueError(f"creepage-exceptions file must carry an {EXCEPTIONS_KEY!r} list")
    if not isinstance(raw, list):
        raise ValueError(f"{EXCEPTIONS_KEY!r} must be a list, got {type(raw).__name__}")
    if not raw:
        raise ValueError(f"{EXCEPTIONS_KEY!r} must declare at least one exception")
    out: list[CreepageException] = []
    seen: set[tuple[str, tuple[str, str], str]] = set()
    for i, entry in enumerate(raw):
        where = f"{EXCEPTIONS_KEY}[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object, got {type(entry).__name__}")
        if set(entry) != {"footprint", "pads", "metric", "reason"}:
            raise ValueError(f"{where} must have exactly the keys footprint, pads, metric, reason")
        footprint = entry["footprint"]
        if not isinstance(footprint, str) or not footprint.strip():
            raise ValueError(f"{where}.footprint must be a non-empty reference string")
        pads = entry["pads"]
        if not isinstance(pads, list) or len(pads) != 2:
            raise ValueError(f"{where}.pads must be a list of exactly two pad numbers")
        norm_pads: list[str] = []
        for pad in pads:
            if isinstance(pad, bool) or not isinstance(pad, (int, str)):
                raise ValueError(f"{where}.pads entries must be pad numbers (string or integer)")
            norm_pads.append(str(pad).strip())
        if not all(norm_pads):
            raise ValueError(f"{where}.pads entries must be non-empty pad numbers")
        if norm_pads[0] == norm_pads[1]:
            raise ValueError(f"{where}.pads must name two distinct pads")
        metric = entry["metric"]
        if metric not in _EXCEPTION_METRICS:
            raise ValueError(
                f"{where}.metric must be one of {', '.join(_EXCEPTION_METRICS)}, got {metric!r}"
            )
        reason = entry["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"{where}.reason is required (the reason makes the exception reviewable)"
            )
        footprint = footprint.strip()
        pad_key = (
            (norm_pads[0], norm_pads[1])
            if norm_pads[0] <= norm_pads[1]
            else (norm_pads[1], norm_pads[0])
        )
        dedup = (footprint, pad_key, metric)
        if dedup in seen:
            raise ValueError(
                f"{where} duplicates the exception for {footprint} pads "
                f"{pad_key[0]}/{pad_key[1]} ({metric})"
            )
        seen.add(dedup)
        out.append(
            CreepageException(
                footprint=footprint, pads=pad_key, metric=metric, reason=reason.strip()
            )
        )
    return out


def _scoped_exception_maps(
    pcb: PCB, exceptions: Sequence[CreepageException]
) -> tuple[dict[tuple[str, tuple[str, str]], dict[str, str]], set[frozenset[int]]]:
    """Validate scoped exceptions against the board and build the lookup maps (#10317).

    Returns ``(waivers, affected)``:

    * ``waivers`` -- ``{(footprint_ref, sorted pad pair): {metric: reason}}``,
      the per-row waiver lookup of the decomposed pad-pair rows.
    * ``affected`` -- the set of net-number pairs (unordered) carrying at
      least one exception; those pairs are decomposed instead of collapsed.

    Raises:
        CreepageExceptionError: when a selector is invalid or ambiguous -- the
            footprint is absent or duplicated, a pad number does not exist,
            one pad number spans several nets, a pad carries no net, or both
            pads sit on the same net.  An invalid or ambiguous selector can
            never waive a finding.
    """
    by_ref: dict[str, list[Any]] = {}
    for fp in pcb.footprints:
        if fp.reference:
            by_ref.setdefault(fp.reference, []).append(fp)
    waivers: dict[tuple[str, tuple[str, str]], dict[str, str]] = {}
    affected: set[frozenset[int]] = set()
    for ex in exceptions:
        pads_desc = f"{ex.footprint} pads {ex.pads[0]}/{ex.pads[1]}"
        matches = by_ref.get(ex.footprint, [])
        if not matches:
            raise CreepageExceptionError(
                f"{pads_desc}: footprint {ex.footprint!r} is not on the board"
            )
        if len(matches) > 1:
            raise CreepageExceptionError(
                f"{pads_desc}: footprint reference {ex.footprint!r} is ambiguous "
                f"({len(matches)} footprints carry it)"
            )
        nets: list[int] = []
        for pad_num in ex.pads:
            pads = [p for p in matches[0].pads if p.number == pad_num]
            if not pads:
                raise CreepageExceptionError(
                    f"{pads_desc}: footprint {ex.footprint!r} has no pad {pad_num!r}"
                )
            pad_nets = {p.net_number for p in pads}
            if len(pad_nets) > 1:
                raise CreepageExceptionError(
                    f"{pads_desc}: pad {pad_num!r} of {ex.footprint!r} is ambiguous "
                    "(pads with this number sit on several nets)"
                )
            nets.append(pad_nets.pop())
        net_a, net_b = nets
        if net_a == 0 or net_b == 0:
            raise CreepageExceptionError(
                f"{pads_desc}: both pads must carry assigned nets (found an unconnected pad)"
            )
        if net_a == net_b:
            raise CreepageExceptionError(
                f"{pads_desc}: pads {ex.pads[0]} and {ex.pads[1]} of {ex.footprint!r} "
                "are on the same net; an exception needs two different nets"
            )
        waivers.setdefault((ex.footprint, ex.pads), {})[ex.metric] = ex.reason
        affected.add(frozenset((net_a, net_b)))
    return waivers, affected


# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------


@dataclass
class CreepagePair:
    """One evaluated (HV-net, other-conductor | board-edge) census row.

    ``clearance_mm`` is the straight-line copper gap; ``creepage_mm`` is the
    slot-aware surface path (``>= clearance_mm``).

    Threshold sources (phase 2, #4332):

    * ``min_mm`` -- the operator's manual override (``--min``), or ``None``.
    * ``required_creepage_mm`` -- creepage derived from an IEC standard table,
      or ``None`` when no ``--standard`` was supplied.
    * ``required_clearance_mm`` -- clearance derived from the standard, or
      ``None`` (phase-1 mode never thresholds clearance).

    When both a manual ``min_mm`` and a derived ``required_creepage_mm`` are
    present, the **stricter (larger)** governs (see :attr:`governing_creepage_mm`
    and :attr:`governing_bound`).  ``provenance`` carries the structured
    standard citation for the derived requirements (empty in phase-1 mode).
    """

    net_a: str
    net_b: str
    kind: str  # "conductor" | "edge"
    layer: str  # copper layer of the binding measurement, or "*" for edges
    clearance_mm: float
    creepage_mm: float
    min_mm: float | None = None
    required_creepage_mm: float | None = None
    required_clearance_mm: float | None = None
    provenance: dict[str, Any] = field(default_factory=dict)
    # Footprint relationship of the binding measurement (#4403).  ``"board"``
    # is a layout-fixable net-to-net (or net-to-edge) approach; ``"same_footprint"``
    # means the binding gap is between two pads of a SINGLE footprint (component
    # pin pitch), which the board layout cannot change -- per IEC 60664-1 that is
    # functional insulation governed by the component's own rating, not the
    # board's creepage tables.
    relationship: str = "board"  # "board" | "same_footprint" | "attach_zone"
    # Set True only when the operator passes ``--waive-same-footprint`` AND this
    # pair is ``relationship == "same_footprint"``.  A waived pair is still listed
    # (annotated WAIVED) but is excluded from :attr:`CreepageReport.gate_passed`.
    # It NEVER affects the raw :attr:`CreepageReport.passed` (the safety gate).
    waived: bool = False
    # Attach-zone residual (#8028).  Only set when ``relationship ==
    # "attach_zone"``: the pair's minimum measured with the copper inside the
    # router's #4506 attach zone(s) clipped away, across every layer the zone
    # covers (a waived witness must never mask a failing one elsewhere on the
    # same pair, softstart#88).  ``residual_creepage_mm is None`` means no
    # copper of one net remains outside the zone, i.e. nothing left to fail.
    residual_clearance_mm: float | None = None
    residual_creepage_mm: float | None = None
    residual_layer: str | None = None
    residual_witness_mm: tuple[float, float] | None = None
    # Closest-point witness of the binding measurement (#8301): ``{"point_a_mm",
    # "point_b_mm", "item_a", "item_b"}`` in board mm.  Straight-line closest
    # points -- for slot-detour rows (creepage > clearance) they mark the
    # clearance gap, not the detour path.
    witness: dict[str, Any] | None = None
    # Floating-island hop (#8548): label of the net-0 (netless) copper item whose
    # ``HV->island + island->other`` path is shorter than the direct gap and so
    # binds this row.  ``None`` (and omitted from JSON) when the direct gap binds.
    via_floating: str | None = None
    # NB (#8548): when ``via_floating`` is set, ``witness`` still marks the
    # direct HV<->other gap, not the island path; ``clearance_mm`` /
    # ``creepage_mm`` are the (shorter) island-path values.  Chains through
    # several islands are not searched (single hop only).
    #
    # Cross-face bore/edge path (#9704): label of the non-plated bore rim
    # (``REF.pin``), milled slot (``slot@(x,y)``) or board outline
    # (``Edge.Cuts``) whose ``face-A conductor -> rim`` + board thickness +
    # ``rim -> face-B conductor`` surface path binds this row.  ``None`` (and
    # omitted from JSON) when no cross-face path binds.  As with
    # ``via_floating``, ``witness`` still marks the closest approach, not the
    # through-bore path.
    via_bore: str | None = None
    # Scoped per-pad-pair exception identity (#10317).  ``footprint_ref`` /
    # ``pad_numbers`` name the reviewed component and its pad pair; they are
    # set only on the per-pad-pair ``same_footprint`` rows an exception file
    # triggers (every other row keeps the collapsed binding-row identity and
    # serialises unchanged).  ``exception_waivers`` maps each waived metric
    # (``"creepage"`` / ``"clearance"``) to the operator's reviewed reason.
    footprint_ref: str | None = None
    pad_numbers: tuple[str, str] | None = None
    exception_waivers: dict[str, str] = field(default_factory=dict)
    # Governing voltage difference (V) of a selected-pair diagnostic row (#10342).
    # ``None`` on every full-census row, so the census schema is unchanged.
    governing_voltage_v: float | None = None
    # Routed-edge tolerance (Issue #10929): the same conductor-to-edge spacing
    # re-measured against the external Edge.Cuts profile contracted inward by
    # the resolved edge-position uncertainty, as ``{"clearance_mm",
    # "creepage_mm", "margin_mm", "pass", "witness", ["note"]}``.  ``None`` (and
    # omitted from JSON) on every row of an artwork-only census.  When set the
    # row's own ``clearance_mm`` / ``creepage_mm`` / ``witness`` stay the
    # artwork measurement and the row passes only if both clear their bounds.
    contracted_perimeter: dict[str, Any] | None = None

    @property
    def contracted_passed(self) -> bool:
        """``True`` when no contracted perimeter gates this row, or it clears its bounds."""
        return self.contracted_perimeter is None or bool(self.contracted_perimeter["pass"])

    # Net-wide direct copper gaps on each outer face when the witness lies on
    # an inner layer. A face without a common pair reports
    # ``{"status": "no common pair"}``; the mapping is never empty.
    outer_face_copper_gaps: dict[str, dict[str, Any]] | None = None

    @property
    def residual_passed(self) -> bool:
        """``True`` when the copper OUTSIDE the attach zone still clears its bounds.

        Vacuously ``True`` when no copper remains outside the zone.  Only
        meaningful for ``relationship == "attach_zone"`` rows.
        """
        if self.residual_creepage_mm is None:
            return True
        if self.residual_creepage_mm < self.governing_creepage_mm - _PASS_TOLERANCE:
            return False
        if self.required_clearance_mm is not None and self.residual_clearance_mm is not None:
            return self.residual_clearance_mm >= self.required_clearance_mm - _PASS_TOLERANCE
        return True

    @property
    def governing_creepage_mm(self) -> float:
        """The effective required creepage: the stricter of manual / derived.

        At least one of ``min_mm`` / ``required_creepage_mm`` is always set
        (validated by the CLI before the census is built).
        """
        candidates = [v for v in (self.min_mm, self.required_creepage_mm) if v is not None]
        if not candidates:
            # Defensive: no threshold supplied -> nothing to clear.
            return 0.0
        return max(candidates)

    @property
    def governing_bound(self) -> str:
        """Which threshold governs the creepage pass/fail decision."""
        has_min = self.min_mm is not None
        has_derived = self.required_creepage_mm is not None
        if has_min and has_derived:
            # Tie or derived-larger -> derived governs (conservative default).
            if self.required_creepage_mm >= self.min_mm:  # type: ignore[operator]
                return "derived"
            return "manual (--min)"
        if has_derived:
            return "derived"
        return "manual (--min)"

    @property
    def artwork_margin_mm(self) -> float:
        """Creepage headroom of the artwork measurement alone (Issue #10929)."""
        return self.creepage_mm - self.governing_creepage_mm

    @property
    def margin_mm(self) -> float:
        """Binding creepage headroom over the governing requirement (negative == fail).

        The artwork figure, or the smaller of it and the contracted-perimeter
        headroom when a routed-edge tolerance gates this row (Issue #10929), so
        a negative value always accompanies ``pass is False``.
        """
        margin = self.artwork_margin_mm
        if self.contracted_perimeter is not None:
            margin = min(margin, float(self.contracted_perimeter["margin_mm"]))
        return margin

    @property
    def clearance_margin_mm(self) -> float | None:
        """Clearance headroom over the derived requirement, or ``None``."""
        if self.required_clearance_mm is None:
            return None
        return self.clearance_mm - self.required_clearance_mm

    @property
    def creepage_passed(self) -> bool:
        """``True`` when the surface path clears the governing creepage bound."""
        return self.creepage_mm >= self.governing_creepage_mm - _PASS_TOLERANCE

    @property
    def clearance_passed(self) -> bool:
        """``True`` when through-air clearance clears its derived requirement.

        Vacuously ``True`` in phase-1 mode (no clearance requirement).
        """
        if self.required_clearance_mm is None:
            return True
        return self.clearance_mm >= self.required_clearance_mm - _PASS_TOLERANCE

    @property
    def artwork_passed(self) -> bool:
        """``True`` when the artwork measurement clears both bounds on its own."""
        return self.creepage_passed and self.clearance_passed

    @property
    def passed(self) -> bool:
        """``True`` only when BOTH creepage and clearance clear their bounds.

        A contracted external perimeter (Issue #10929) must clear them too.
        """
        return self.artwork_passed and self.contracted_passed

    @property
    def waived_creepage(self) -> bool:
        """``True`` when a scoped exception covers this row's creepage verdict (#10317)."""
        return "creepage" in self.exception_waivers

    @property
    def waived_clearance(self) -> bool:
        """``True`` when a scoped exception covers this row's clearance verdict (#10317)."""
        return "clearance" in self.exception_waivers

    @property
    def gate_row_passed(self) -> bool:
        """Waiver-aware row verdict the exit-code gate keys on (#4403 broad, #10317 scoped).

        A row waived outright (``waived`` -- the broad same-footprint waiver or
        a passing attach-zone residual) passes.  Otherwise a metric named by a
        scoped exception passes even when its raw verdict fails, so waiving a
        reviewed creepage shortfall leaves a failing air-clearance check on
        the same pads active, and vice versa.  Without any waiver this is
        exactly :attr:`passed`; the raw verdict never changes, so the
        waiver-blind :attr:`CreepageReport.passed` (what ``kct audit`` keys
        on) is unaffected.  A contracted external perimeter (Issue #10929)
        is never waived here: no reviewed-exception metric covers it, so it
        must clear on its own.
        """
        if self.waived:
            return True
        creep_ok = self.creepage_passed or self.waived_creepage
        clear_ok = self.clearance_passed or self.waived_clearance
        return creep_ok and clear_ok and self.contracted_passed

    def to_dict(self) -> dict[str, Any]:
        # Phase-1 backward compatibility: with no derived requirement (manual
        # --min only) the JSON schema matched phase 1 byte-for-byte.  The
        # additive ``relationship`` key (#4403) intentionally changes that
        # schema in BOTH phase-1 and phase-2 rows -- the serialization
        # drift-guard tests were updated to include it.  ``waived`` is emitted
        # only on the rows the operator actually waived.
        base = {
            "net_a": self.net_a,
            "net_b": self.net_b,
            "kind": self.kind,
            "layer": self.layer,
            "clearance_mm": round(self.clearance_mm, 4),
            "creepage_mm": round(self.creepage_mm, 4),
            "margin_mm": round(self.margin_mm, 4),
            "relationship": self.relationship,
            "pass": self.passed,
        }
        if self.waived:
            base["waived"] = True
        # Scoped per-pad-pair exception identity (#10317): emitted only on the
        # rows an exception file decomposed, so every other row serialises
        # byte-identically to the pre-#10317 schema.  ``gate_pass`` gives the
        # row's waiver-aware verdict (a partially waived pair shows its
        # remaining failure as ``false``).
        if self.outer_face_copper_gaps is not None:
            base["witness_layer_location"] = "internal_copper_layer"
            base["net_pair_outer_face_copper_gaps"] = self.outer_face_copper_gaps
            base["net_pair_outer_face_copper_gaps_basis"] = OUTER_FACE_GAPS_BASIS
        if self.footprint_ref is not None and self.pad_numbers is not None:
            base["footprint"] = self.footprint_ref
            base["pads"] = [self.pad_numbers[0], self.pad_numbers[1]]
        if self.exception_waivers:
            base["exception"] = dict(self.exception_waivers)
            base["gate_pass"] = self.gate_row_passed
        if self.via_floating is not None:
            base["via_floating"] = self.via_floating
        if self.via_bore is not None:
            base["via_bore"] = self.via_bore
        if self.governing_voltage_v is not None:
            base["governing_voltage_v"] = round(self.governing_voltage_v, 4)
        if self.witness is not None:
            witness: dict[str, Any] = {
                "point_a_mm": [round(v, 4) for v in self.witness["point_a_mm"]],
                "point_b_mm": [round(v, 4) for v in self.witness["point_b_mm"]],
                "item_a": self.witness["item_a"],
                "item_b": self.witness["item_b"],
            }
            if "edge_boundary" in self.witness:
                witness["edge_boundary"] = self.witness["edge_boundary"]
            if "edge_boundary_note" in self.witness:
                witness["edge_boundary_note"] = self.witness["edge_boundary_note"]
            if "edge_contour_id" in self.witness:
                witness["edge_contour_id"] = self.witness["edge_contour_id"]
            if "external_perimeter_clearance_mm" in self.witness:
                witness["external_perimeter_clearance_mm"] = round(
                    self.witness["external_perimeter_clearance_mm"], 4
                )
            for key in ("external_perimeter_point_a_mm", "external_perimeter_point_b_mm"):
                if key in self.witness:
                    witness[key] = [round(v, 4) for v in self.witness[key]]
            base["witness"] = witness
        if self.contracted_perimeter is not None:
            # Routed-edge tolerance (Issue #10929): the row above is the
            # artwork measurement; keep its own verdict visible next to the
            # contracted one that ``pass`` / ``margin_mm`` now gate on.
            base["artwork_margin_mm"] = round(self.artwork_margin_mm, 4)
            base["artwork_pass"] = self.artwork_passed
            base["contracted_perimeter"] = _contracted_dict(self.contracted_perimeter)
        if self.relationship == "attach_zone":
            base["residual_pass"] = self.residual_passed
            if self.residual_creepage_mm is not None:
                base["residual_creepage_mm"] = round(self.residual_creepage_mm, 4)
            if self.residual_clearance_mm is not None:
                base["residual_clearance_mm"] = round(self.residual_clearance_mm, 4)
            if self.residual_layer is not None:
                base["residual_layer"] = self.residual_layer
            if self.residual_witness_mm is not None:
                base["residual_witness_mm"] = [round(v, 4) for v in self.residual_witness_mm]
        if self.required_creepage_mm is None:
            return base
        # Phase-2 (standard) mode: attach the derived requirements + provenance.
        base["required_creepage_mm"] = round(self.required_creepage_mm, 4)
        base["governing_bound"] = self.governing_bound
        if self.min_mm is not None:
            base["min_mm"] = self.min_mm
        if self.required_clearance_mm is not None:
            base["required_clearance_mm"] = round(self.required_clearance_mm, 4)
            cm = self.clearance_margin_mm
            base["clearance_margin_mm"] = round(cm, 4) if cm is not None else None
            base["creepage_pass"] = self.creepage_passed
            base["clearance_pass"] = self.clearance_passed
        base["provenance"] = self.provenance
        return base


@dataclass
class CreepageReport:
    """Full census of HV creepage/clearance pairs for a board.

    In phase-1 mode (manual ``--min`` only) ``standard`` is ``None`` and the
    serialized schema is the phase-1 schema (plus the additive report-level
    verdict keys ``gate_passed`` / ``waived_count``, #4687).  In phase-2 mode a
    ``standard`` context (id/edition/PD/material group + derived-requirement
    provenance) is attached.
    """

    net_class: str
    min_mm: float | None
    hv_nets: list[str] = field(default_factory=list)
    pairs: list[CreepagePair] = field(default_factory=list)
    board: str = ""
    # Phase-2 (#4332) standard context -- None in phase-1 (manual --min) mode.
    standard: str | None = None
    standard_edition: str | None = None
    working_voltage: float | None = None
    pollution_degree: int | None = None
    material_group: str | None = None
    # Dimension X (mm) used to bridge narrow cutouts (#7058).
    dimension_x_mm: float | None = None
    required_creepage_mm: float | None = None
    required_clearance_mm: float | None = None
    creepage_provenance: dict[str, Any] = field(default_factory=dict)
    clearance_provenance: dict[str, Any] = field(default_factory=dict)
    # Per-net voltage model (#4371).  None in single-voltage / phase-1 modes;
    # a ``{net_name: volts}`` map when the requirement is derived per pair from
    # ``|ΔV|`` instead of one global working voltage.  When set, the report-level
    # ``required_creepage_mm`` / ``working_voltage`` are ``None`` (per-pair).
    voltage_map: dict[str, VoltageInterval] | None = None
    edge_voltage: float = 0.0
    # Insulation type the derived requirement assumed (issue #7082): "basic",
    # "supplementary" or "reinforced".  None in phase-1 (manual --min) mode.
    insulation: str | None = None
    # Optional explicit clearance voltage overrides (issue #11439).  None when
    # omitted (and omitted from JSON so default reports are unchanged).
    rated_supply_voltage: float | None = None
    recurring_peak_voltage: float | None = None
    # Count of net-0 (netless) copper items seen across all copper layers
    # (#8548).  They are treated as floating conductors: a single hop through one
    # can shorten an HV<->other path.  Net-0 zone fills are NOT collected, so they
    # are not counted or used.
    netless_items: int = 0
    # Board thickness used by cross-face bore/edge paths (#9704) and where it
    # came from (``"order"`` finished thickness | ``"stackup"`` strata sum | ``"general"`` header
    # ``(general (thickness X))``, #9746 | ``"default"`` 1.6 mm).  ``None``
    # (and omitted from JSON) when the census evaluated no cross-face candidate
    # -- e.g. every conductor sits on one face -- so such boards serialise
    # exactly as before #9704.
    board_thickness_mm: float | None = None
    board_thickness_source: str | None = None
    board_thickness_declarations_mm: dict[str, float] | None = None
    # Scoped per-pad-pair exceptions that matched no census row (#10317): their
    # net pair was not audited, so they waived nothing.  ``None`` (and omitted
    # from JSON) when no exception file was supplied.
    exceptions_unused: list[str] | None = None
    # Selected-pair diagnostic (#10342).  ``None`` for a full census; otherwise
    # the de-duplicated requested ``(net_a, net_b)`` names, in request order.
    # Such a report measures ONLY these pairs and is never release evidence.
    selected_pairs: list[tuple[str, str]] | None = None
    # Requested pairs that could not be measured: ``{"nets": [a, b], "reason":
    # <token>, "detail": <text>}``.  Any entry fails the verdicts below.
    unresolved_pairs: list[dict[str, Any]] = field(default_factory=list)
    # Routed-edge tolerance (Issue #10929): the resolved edge-position
    # uncertainty the ``kind="edge"`` rows were screened against, or ``None``
    # for an artwork-only census (then omitted from JSON).
    outline_uncertainty: OutlineUncertainty | None = None
    # Assembly package-lead air clearance (Issue #11438): one row per component
    # pin pair bridging an audited net pair, measured between the pin solids a
    # reviewed sidecar maps.  ``None`` (and omitted from JSON) unless ``kct
    # creepage`` activated it, so every other consumer of the census is
    # unchanged.  When set, an assessed pin pair below its clearance fails
    # :attr:`passed` and :attr:`gate_passed` alike; :attr:`board_passed` keeps
    # the PCB copper verdict on its own.
    assembly_clearance: AssemblyClearanceReport | None = None

    @property
    def is_selected_diagnostic(self) -> bool:
        """``True`` for a limited selected-pair diagnostic (#10342)."""
        return self.selected_pairs is not None

    @property
    def passed(self) -> bool:
        """``True`` when every pair clears its bounds (vacuously true if empty).

        This is the RAW, un-waived result.  The manufacturing-readiness gate
        (``kct audit`` -> :class:`IsolationStatus`) keys off THIS property, so a
        same-footprint waiver must NEVER flow into it -- an unqualified
        component-internal shortfall still blocks manufacturing by default
        (#4403 safety guard).  Only :attr:`gate_passed` honors waivers, and only
        the standalone ``kct creepage`` CLI opts into it.  An assembly
        package-lead failure (#11438) is a raw failure too: no waiver covers it.
        """
        return self.board_passed and self.assembly_passed

    @property
    def board_passed(self) -> bool:
        """``True`` when every PCB copper pair clears its bounds, assembly aside.

        The raw, waiver-blind census verdict exactly as :attr:`passed`
        reported it before assembly clearance existed (#11438), so a reviewer
        can tell a verified board from an unassessed or failing component
        termination.
        """
        return not self.unresolved_pairs and all(p.passed for p in self.pairs)

    @property
    def assembly_passed(self) -> bool:
        """``True`` when no assessed package pin pair falls below its clearance."""
        return self.assembly_clearance is None or self.assembly_clearance.failing_count == 0

    @property
    def gate_passed(self) -> bool:
        """``True`` when every non-waived pair/metric clears its bounds (#4403, #10317).

        Identical to :attr:`passed` unless the operator waived pairs via
        ``kct creepage --waive-same-footprint`` / ``--waive-attach-zone``
        (whole rows) or a ``--exceptions`` file (per pad pair AND per metric:
        a creepage exception leaves a failing air-clearance check on the same
        pads active).  Waived rows remain listed (annotated WAIVED) but drop
        out of this exit-code gate so the actionable board-level defects are
        no longer buried under component-rating residuals.
        """
        board_gate = not self.unresolved_pairs and all(p.gate_row_passed for p in self.pairs)
        return board_gate and self.assembly_passed

    @property
    def gate_waived_count(self) -> int:
        """Number of raw failures accepted by a whole-row or scoped waiver."""
        return sum(not pair.passed and pair.gate_row_passed for pair in self.pairs)

    @property
    def has_hv_nets(self) -> bool:
        return bool(self.hv_nets)

    @property
    def uses_standard(self) -> bool:
        return self.standard is not None

    @property
    def uses_voltage_map(self) -> bool:
        """``True`` when the requirement is derived per pair from ``|ΔV|``."""
        return self.voltage_map is not None

    def to_dict(self) -> dict[str, Any]:
        d = self._census_dict()
        # Several witnesses (including board and same-footprint measurements)
        # can belong to one unordered net pair. Keep unresolved requests separate.
        measured = set()
        failing = set()
        for row in self.pairs:
            key = tuple(sorted((row.net_a, row.net_b)))
            measured.add(key)
            if not row.passed:
                failing.add(key)
        d["measured_net_pair_count"] = len(measured)
        d["failing_measured_net_pair_count"] = len(failing)
        if self.selected_pairs is not None:
            d["diagnostic"] = {
                "mode": "selected_pairs",
                "limited": True,
                "complete_census": False,
                "notice": SELECTED_PAIR_NOTICE,
                "requested_pairs": [list(p) for p in self.selected_pairs],
            }
            d["unresolved_pairs"] = list(self.unresolved_pairs)
        if self.assembly_clearance is not None:
            d["board_passed"] = self.board_passed
            d["assembly_clearance"] = self.assembly_clearance.to_dict()
        return d

    def _census_dict(self) -> dict[str, Any]:
        # Verdict semantics (#4687): ``passed`` is the RAW, waiver-blind result
        # (what ``kct audit`` keys off); ``gate_passed`` is the waiver-aware
        # verdict the standalone CLI exit code follows.  Both are always
        # serialized so JSON consumers can gate unconditionally on
        # ``gate_passed`` -- without waivers the two are identical.
        waived_count = sum(1 for p in self.pairs if p.waived)
        thickness: dict[str, Any] = {}
        if self.board_thickness_mm is not None:
            thickness["board_thickness_mm"] = round(self.board_thickness_mm, 4)
            thickness["board_thickness_source"] = self.board_thickness_source
        if self.board_thickness_declarations_mm is not None:
            thickness["board_thickness_declarations_mm"] = self.board_thickness_declarations_mm
        # waived_count is the historical count of whole-row waiver flags.
        # For scoped exceptions also report how many raw failures actually cleared.
        exc: dict[str, Any] = {}
        if self.exceptions_unused is not None:
            exc["gate_waived_count"] = self.gate_waived_count
            if self.exceptions_unused:
                exc["exceptions_unused"] = list(self.exceptions_unused)
        # Routed-edge tolerance (Issue #10929): emitted only when active, so an
        # artwork-only census serialises exactly as before.
        outline: dict[str, Any] = {}
        if self.outline_uncertainty is not None:
            outline["outline"] = self.outline_uncertainty.to_dict()
        # Phase-1 backward compatibility: no standard -> phase-1 schema (plus
        # the additive verdict keys above, #4687).
        if self.standard is None:
            return {
                "board": self.board,
                "net_class": self.net_class,
                "min_mm": self.min_mm,
                "hv_nets": list(self.hv_nets),
                "pair_count": len(self.pairs),
                "pairs": [p.to_dict() for p in self.pairs],
                "passed": self.passed,
                "gate_passed": self.gate_passed,
                "waived_count": waived_count,
                "netless_items": self.netless_items,
                "netless_treatment": "floating",
                **thickness,
                **exc,
                **outline,
            }
        d: dict[str, Any] = {
            "board": self.board,
            "net_class": self.net_class,
            "min_mm": self.min_mm,
            "standard": self.standard,
            "standard_edition": self.standard_edition,
            "working_voltage_v": self.working_voltage,
            "pollution_degree": self.pollution_degree,
            "material_group": self.material_group,
            "dimension_x_mm": self.dimension_x_mm,
            "insulation": self.insulation,
            "required_creepage_mm": (
                round(self.required_creepage_mm, 4)
                if self.required_creepage_mm is not None
                else None
            ),
            "required_clearance_mm": (
                round(self.required_clearance_mm, 4)
                if self.required_clearance_mm is not None
                else None
            ),
            "creepage_provenance": self.creepage_provenance,
            "clearance_provenance": self.clearance_provenance,
            "hv_nets": list(self.hv_nets),
            "pair_count": len(self.pairs),
            "pairs": [p.to_dict() for p in self.pairs],
            "passed": self.passed,
            "gate_passed": self.gate_passed,
            "waived_count": waived_count,
            "netless_items": self.netless_items,
            "netless_treatment": "floating",
            **thickness,
            **exc,
            **outline,
        }
        # Per-net voltage mode (#4371): the requirement varies per pair, so the
        # report-level scalar requirement / working voltage are null (already set
        # to None by the caller) and we echo the voltage source instead.  These
        # keys are added ONLY in map mode, so single-voltage output is unchanged.
        if self.voltage_map is not None:
            d["voltage_source"] = "per-pair |dV| (voltage-map)"
            # Backward-compat (#4411): echo a degenerate interval (lo == hi) as a
            # bare scalar so an all-scalar map serialises byte-identically to the
            # pre-range schema; a genuine swing surfaces as ``{"min", "max"}``.
            d["voltage_map"] = {
                name: (iv.lo if iv.is_degenerate else {"min": iv.lo, "max": iv.hi})
                for name, iv in self.voltage_map.items()
            }
            d["edge_voltage_v"] = self.edge_voltage
        if self.rated_supply_voltage is not None:
            d["rated_supply_voltage_v"] = self.rated_supply_voltage
        if self.recurring_peak_voltage is not None:
            d["recurring_peak_voltage_v"] = self.recurring_peak_voltage
        return d


# ---------------------------------------------------------------------------
# HV net selection (reuses existing net-class plumbing -- no new classifier)
# ---------------------------------------------------------------------------


def resolve_hv_nets(
    pcb: PCB,
    net_class: str,
    net_class_map: dict[str, NetClassRouting] | None = None,
    *,
    voltage_map: dict[str, VoltageInterval] | None = None,
    edge_voltage: float = 0.0,
    census_threshold: float | None = None,
) -> dict[int, str]:
    """Return ``{net_number: net_name}`` for nets belonging to ``net_class``.

    Selection order (no new classification mechanism is introduced):

    1. **Explicit map** -- when ``net_class_map`` is supplied (parsed by
       :func:`kicad_tools.router.rules.net_class_map_from_dict`), a net whose
       name maps to a :class:`NetClassRouting` whose ``name`` matches
       ``net_class`` (case-insensitive) is selected.
    2. **Name-pattern fallback** -- for any net NOT resolved by the map, the
       existing :func:`kicad_tools.router.net_class.classify_from_name` is
       consulted and its :class:`NetClass` value compared to ``net_class``
       (case-insensitive).  This lets ``--net-class power`` work without a map.
    3. **Mains/HV name fallback** -- when ``net_class`` is ``HV`` (the default),
       the :class:`NetClass` enum has no HV member, so ``classify_from_name``
       can never return ``"HV"`` and step 2 is unreachable for the HV group
       (issue #4354).  Any unmapped net whose name carries a strong mains/HV
       signal (:data:`MAINS_NAME_RE` -- ``AC_LINE``, ``AC_NEUTRAL``,
       ``FUSED_LINE``, ``*MAINS*``, ``HV*``, ``LIVE``,
       ``NEUTRAL`` ...) is therefore selected here.  An explicit map entry
       always wins (step 1), so operator-supplied classification is never
       overridden by this fallback.
    4. **Voltage-derived union** (issue #4401) -- when both ``voltage_map`` and
       ``census_threshold`` are supplied, every net whose worst-case magnitude
       relative to ``edge_voltage`` -- ``max(|lo - edge|, |hi - edge|)`` over its
       mapped interval (#4411) -- is at least ``census_threshold`` volts is
       added, **in union** with the class/name selection above.  This closes the
       false-pass where a high-|V| net carrying a non-HV routing class (e.g. a
       ``±150 V`` gate-drive net classed ``Digital``) was silently excluded from
       the census.  Keys are normalised with :func:`_norm_net_key`, matching the
       census's own leading-``/`` convention.  The union never *removes* a
       class-selected net, so a class-``HV`` net at low/unmapped voltage is
       still audited.

    ``voltage_map``/``edge_voltage``/``census_threshold`` all default to the
    no-op path: with no map (or ``census_threshold=None``) the output is
    byte-identical to the class/name selection alone.
    """
    from kicad_tools.router.net_class import classify_from_name

    target = net_class.strip().lower()
    net_class_map = net_class_map or {}

    selected: dict[int, str] = {}
    for net in pcb.nets.values():
        if net.number == 0 or not net.name:
            continue
        routing = net_class_map.get(net.name)
        if routing is not None:
            if (routing.name or "").strip().lower() == target:
                selected[net.number] = net.name
            continue
        # Name-pattern fallback for nets not covered by the map.
        classification = classify_from_name(net.name)
        if classification is not None and classification.value.strip().lower() == target:
            selected[net.number] = net.name
            continue
        # Broadened mains/HV fallback for the HV group (issue #4354): there is
        # no NetClass.HV, so classify_from_name never yields "hv" above.
        if target == "hv" and MAINS_NAME_RE.search(net.name):
            selected[net.number] = net.name

    # Voltage-derived union (issue #4401): pull in any mapped net whose
    # potential differs from the board-edge reference by >= the threshold,
    # regardless of its routing class.  Union, not replace.
    if voltage_map is not None and census_threshold is not None:
        norm_vmap = {_norm_net_key(k): _as_interval(v) for k, v in voltage_map.items()}
        for net in pcb.nets.values():
            if net.number == 0 or not net.name:
                continue
            iv = norm_vmap.get(_norm_net_key(net.name))
            if iv is not None:
                # Worst-case magnitude relative to the edge (#4411): a net that
                # swings across the threshold in EITHER extreme is pulled in.
                worst = max(abs(iv.lo - edge_voltage), abs(iv.hi - edge_voltage))
                if worst >= census_threshold:
                    selected[net.number] = net.name

    return selected


# ---------------------------------------------------------------------------
# Copper geometry (reuses the existing shapely primitives)
# ---------------------------------------------------------------------------


def _net_geoms_on_layer(pcb: PCB, layer_name: str) -> dict[int, list[Any]]:
    """Collect per-net copper shapely geometries on a single copper layer.

    Thin wrapper over :func:`_net_labelled_geoms_on_layer` that drops labels.
    """
    return {
        net: [g for g, _ in items]
        for net, items in _net_labelled_geoms_on_layer(pcb, layer_name).items()
    }


def _item_label(kind: str, uuid: str | None) -> str:
    """``kind:uuid`` item label; a missing uuid falls back to the bare kind (#8301)."""
    return f"{kind}:{uuid}" if uuid else kind


def _net_labelled_geoms_on_layer(pcb: PCB, layer_name: str) -> dict[int, list[tuple[Any, str]]]:
    """Collect per-net ``(geometry, item label)`` copper on a single copper layer.

    Reuses ``segment_copper_polygon`` (traces), ``_pad_polygon`` (pads, true
    outline), a buffered point (vias), and ``_fill_solid_region`` (zone fills).
    Labels (#8301): pad ``REF.pin``; ``segment:<uuid>`` / ``arc:<uuid>`` /
    ``via:<uuid>`` / ``zone:<uuid>``.
    """
    from shapely.geometry import LineString, Point  # type: ignore[import-untyped]

    from kicad_tools.core.layers import via_spans_layer
    from kicad_tools.geometry.copper import extends_collinear, segment_copper_polygon
    from kicad_tools.validate.connectivity import ConnectivityValidator
    from kicad_tools.validate.rules.clearance import _pad_polygon

    geoms: dict[int, list[tuple[Any, str]]] = {}

    def _add(net_number: int, geom: Any | None, label: str) -> None:
        if geom is None or getattr(geom, "is_empty", False):
            return
        geoms.setdefault(net_number, []).append((geom, label))

    # Trace segments, with contiguous collinear same-width runs fused into one
    # capsule first (#8303): the per-item cross terms judge where a pair's
    # nearest points lie, which must not depend on how a straight trace was
    # chopped (the router fuses the same way, #8277).
    runs: list[list[Any]] = []  # [start, end, width, net_number, label]
    for seg in pcb.segments_on_layer(layer_name):
        if runs:
            prev = runs[-1]
            if (
                prev[2] == seg.width
                and prev[3] == seg.net_number
                and extends_collinear(prev[0], prev[1], seg.start, seg.end)
            ):
                prev[1] = seg.end
                continue
        # The fused run keeps its first segment's item label (#8301).
        runs.append(
            [
                seg.start,
                seg.end,
                seg.width,
                seg.net_number,
                _item_label("segment", getattr(seg, "uuid", "")),
            ]
        )
    for start, end, width, net_number, label in runs:
        _add(net_number, segment_copper_polygon(start, end, width), label)

    for arc in pcb.arcs_on_layer(layer_name):
        copper = LineString(arc.centerline_points()).buffer(arc.width / 2, quad_segs=64)
        _add(arc.net_number, copper, _item_label("arc", arc.uuid))

    # Pads (true roundrect/oval outline)
    for fp in pcb.footprints:
        for pad in fp.pads:
            if layer_name in pad.layers or "*.Cu" in pad.layers:
                if _is_copperless_hole(pad):
                    continue
                _add(pad.net_number, _pad_polygon(pad, fp), _pad_label(fp, pad))

    # Vias (circular copper barrel on every spanned layer)
    for via in pcb.vias:
        if via_spans_layer(via.layers, layer_name):
            radius = max(getattr(via, "size", 0.0) or 0.0, 0.0) / 2.0
            if radius > 0:
                _add(
                    via.net_number,
                    Point(via.position).buffer(radius),
                    _item_label("via", getattr(via, "uuid", "")),
                )

    # Zone fills (resolved to their net; hole-aware solid region)
    name_to_number = {net.name: net.number for net in pcb.nets.values() if net.name}
    for zone in pcb.zones:
        net_number = zone.net_number
        if net_number == 0 and zone.net_name:
            net_number = name_to_number.get(zone.net_name, 0)
        if net_number == 0:
            continue
        for i, pts in enumerate(zone.filled_polygons):
            if zone.filled_polygon_layer(i) != layer_name:
                continue
            _add(
                net_number,
                ConnectivityValidator._fill_solid_region(pts),
                _item_label("zone", getattr(zone, "uuid", "")),
            )

    return geoms


def _floating_islands(items: Sequence[tuple[Any, str]]) -> list[tuple[Any, str]]:
    """Split net-0 copper on a layer into connected ``(geometry, label)`` islands (#8548).

    Touching / overlapping net-0 items fuse into one conductor; disjoint ones stay
    separate (a union of far-apart fiducials is NOT one conductor).  Each island
    is labelled by the lexicographically first item label that intersects it.
    """
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    if not items:
        return []
    union = unary_union([g for g, _ in items])
    parts = list(union.geoms) if hasattr(union, "geoms") else [union]
    islands: list[tuple[Any, str]] = []
    for part in parts:
        if part.is_empty:
            continue
        labels = sorted(lab for g, lab in items if g.intersects(part))
        islands.append((part, labels[0] if labels else ""))
    return islands


def _is_copperless_hole(pad: Any) -> bool:
    """True for a bare ``np_thru_hole`` pad with no annular copper (#8548).

    Mounting / isolation holes (``size`` <= ``drill``) carry no copper, so they
    are neither a conductor nor a floating island.  An NPTH with an annular
    ring (``size`` > ``drill``) does have copper and is kept.
    """
    if getattr(pad, "type", "") != "np_thru_hole":
        return False
    drill = getattr(pad, "drill", 0.0) or 0.0
    size = getattr(pad, "size", (0.0, 0.0))
    return min(size) <= drill + 1e-9


def _island_hop(
    geom_a: Any,
    geom_b: Any,
    islands: Sequence[tuple[Any, str]],
    obstacles: list[Any],
    clearance: float,
    creepage: float,
) -> tuple[float, float, str | None]:
    """Shortest ``A -> island* -> B`` path vs. the direct gap (#8548, #8579).

    Islands are nodes of a per-layer graph; an edge is the bridged surface path
    between two conductors.  Chains through several islands are searched, so a
    row is never optimistic about a multi-island bridge.

    Returns ``(clearance, creepage, label)``: the (never larger) bounds and the
    label of the first island on the path that binds either one, ``None`` when
    the direct gap wins.

    NOTE (#8579 Gate 2): IEC 60664-1 may treat floating-part segments narrower
    than dimension X as zero.  The standard text has not been read (see the
    UNVERIFIED note on ``DIMENSION_X_MM``), so that rule is deliberately NOT
    applied to island segments here.
    """
    # A path through island i is at least dist(A,i) + dist(i,B) (triangle
    # inequality on straight lines), and via_creep >= via_clear, so an island
    # whose air gaps already sum to >= the direct creepage can never help.
    cand = [(g, lbl) for g, lbl in islands if geom_a.distance(g) + g.distance(geom_b) < creepage]
    if not cand:
        return clearance, creepage, None

    n = len(cand)
    geoms = [geom_a] + [g for g, _ in cand] + [geom_b]
    target = n + 1
    cache: dict[tuple[int, int], tuple[float, float]] = {}

    def edge(i: int, j: int) -> tuple[float, float]:
        key = (i, j) if i < j else (j, i)
        if key not in cache:
            cache[key] = surface_path_length(geoms[key[0]], geoms[key[1]], obstacles, _bridged=True)
        return cache[key]

    def shortest(which: int) -> tuple[float, int | None]:
        """Dijkstra over A(0), islands(1..n), B(n+1); returns (cost, first island)."""
        import heapq

        dist = {0: 0.0}
        first: dict[int, int | None] = {0: None}
        heap: list[tuple[float, int]] = [(0.0, 0)]
        done: set[int] = set()
        while heap:
            d, u = heapq.heappop(heap)
            if u in done:
                continue
            done.add(u)
            if u == target:
                return d, first[u]
            for v in range(1, n + 2):
                if v == u or v in done or (u == 0 and v == target):
                    continue
                nd = d + edge(u, v)[which]
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    first[v] = v if u == 0 else first[u]
                    heapq.heappush(heap, (nd, v))
        return float("inf"), None

    eff_clr, eff_creep = clearance, creepage
    label: str | None = None
    cost, via = shortest(1)
    if via is not None and cost < eff_creep - _PASS_TOLERANCE:
        eff_creep, label = cost, cand[via - 1][1]
    cost, via = shortest(0)
    if via is not None:
        eff_clr = min(eff_clr, cost)
        if label is None and cost < clearance - _PASS_TOLERANCE:
            label = cand[via - 1][1]
    return eff_clr, eff_creep, label


def _pad_label(fp: Any, pad: Any) -> str:
    """Pad item label ``REF.pin`` (bare ``pad`` when the footprint has no refdes)."""
    ref = getattr(fp, "reference", "") or ""
    return f"{ref}.{pad.number}" if ref else _item_label("pad", getattr(pad, "uuid", ""))


Labelled = dict[int, list[tuple[Any, str]]]


def _witness(
    geom_a: Any,
    geom_b: Any,
    items_a: Sequence[tuple[Any, str]],
    items_b: Sequence[tuple[Any, str]] | str,
) -> dict[str, Any] | None:
    """Closest-point witness between two geometries (#8301).

    Points are shapely's straight-line ``nearest_points``; each side's item is
    the labelled geometry nearest to its point.  ``items_b`` may be a plain
    label (e.g. ``"Edge.Cuts"``).  ``None`` when either geometry is empty.
    """
    from shapely.geometry import Point
    from shapely.ops import nearest_points

    if geom_a.is_empty or geom_b.is_empty:
        return None
    pa, pb = nearest_points(geom_a, geom_b)

    def _nearest(pt: Any, items: Sequence[tuple[Any, str]] | str) -> str:
        if isinstance(items, str):
            return items
        if not items:
            return ""
        p = Point(pt.x, pt.y)
        return min(items, key=lambda it: it[0].distance(p))[1]

    return {
        "point_a_mm": (pa.x, pa.y),
        "point_b_mm": (pb.x, pb.y),
        "item_a": _nearest(pa, items_a),
        "item_b": _nearest(pb, items_b),
    }


def _net_union_on_layer(pcb: PCB, layer_name: str) -> dict[int, Any]:
    """Union each net's copper geometries on ``layer_name`` into one shape."""
    from shapely.ops import unary_union

    return {
        net_number: unary_union(parts)
        for net_number, parts in _net_geoms_on_layer(pcb, layer_name).items()
        if parts
    }


# ---------------------------------------------------------------------------
# Footprint-membership index for same-footprint classification (#4403)
# ---------------------------------------------------------------------------


class _FootprintPadIndex:
    """Per-layer footprint -> net -> pad-polygon index (#4403).

    The census unions each net's copper per layer (:func:`_net_union_on_layer`)
    before pairing, which erases which *pad* -- and therefore which *footprint*
    -- produced a binding measurement.  This index recovers that identity so a
    component-internal pad gap (two pads of one package) can be told apart from
    a board-fixable net-to-net approach.

    It attributes the *binding* measurement: a binding pair ``(net_a, net_b)``
    with binding straight-line ``clearance`` on ``layer`` is ``same_footprint``
    iff a **single footprint** holds pads on BOTH nets whose minimum
    pad-to-pad distance on that layer equals the binding ``clearance`` within a
    geometric epsilon.  The equality check matters: two nets can share a
    footprint *and* also approach at a board-level site elsewhere that is the
    true binding minimum -- when the intra-footprint gap is larger than the
    binding clearance, something else (a trace, another package) bound it, so
    the pair is correctly ``board``.

    Reuses the same pad geometry (:func:`_pad_polygon`) and layer-membership
    test as :func:`_net_geoms_on_layer`, and ``fp.reference`` as the footprint
    identity -- the same refdes source the hole-to-hole same-footprint downgrade
    uses (``validate/rules/dimensions.py``).
    """

    def __init__(self, pcb: PCB) -> None:
        from kicad_tools.validate.rules.clearance import _pad_polygon

        # layer -> net_number -> set(fp_ref) that has a pad on that net/layer.
        self._by_net: dict[str, dict[int, set[str]]] = {}
        # layer -> (fp_ref, net_number) -> [pad polygons].
        self._pads: dict[str, dict[tuple[str, int], list[Any]]] = {}
        # Same shape as ``_pads`` but holding the ``REF.pin`` labels (#8301).
        self._labels: dict[str, dict[tuple[str, int], list[str]]] = {}
        # Same shape as ``_pads`` but holding the bare pad numbers, parallel
        # to the polygon lists (#10317) -- the per-pad-pair rows key on them.
        self._numbers: dict[str, dict[tuple[str, int], list[str]]] = {}

        copper_layer_names = [layer.name for layer in pcb.copper_layers]
        for fp in pcb.footprints:
            ref = fp.reference
            if not ref:
                continue
            for pad in fp.pads:
                poly = _pad_polygon(pad, fp)
                if poly is None or getattr(poly, "is_empty", False):
                    continue
                for layer_name in copper_layer_names:
                    if layer_name in pad.layers or "*.Cu" in pad.layers:
                        self._by_net.setdefault(layer_name, {}).setdefault(
                            pad.net_number, set()
                        ).add(ref)
                        self._pads.setdefault(layer_name, {}).setdefault(
                            (ref, pad.net_number), []
                        ).append(poly)
                        self._labels.setdefault(layer_name, {}).setdefault(
                            (ref, pad.net_number), []
                        ).append(_pad_label(fp, pad))
                        self._numbers.setdefault(layer_name, {}).setdefault(
                            (ref, pad.net_number), []
                        ).append(str(pad.number))

    def relationship(self, layer_name: str, net_a: int, net_b: int, clearance_mm: float) -> str:
        """Classify a binding pair as ``"same_footprint"`` or ``"board"``."""
        by_net = self._by_net.get(layer_name)
        pads = self._pads.get(layer_name)
        if not by_net or pads is None:
            return "board"
        shared = by_net.get(net_a, set()) & by_net.get(net_b, set())
        for ref in shared:
            a_polys = pads.get((ref, net_a), [])
            b_polys = pads.get((ref, net_b), [])
            if not a_polys or not b_polys:
                continue
            min_dist = min(pa.distance(pb) for pa in a_polys for pb in b_polys)
            if abs(min_dist - clearance_mm) <= _PASS_TOLERANCE:
                return "same_footprint"
        return "board"

    def shared_pad_union(self, layer_name: str, net_a: int, net_b: int, net: int) -> Any | None:
        """Union of ``net``'s pads on every footprint holding BOTH ``net_a`` and ``net_b``.

        ``None`` when no footprint shares the pair on ``layer_name`` (#8232).
        """
        from shapely.ops import unary_union

        by_net = self._by_net.get(layer_name)
        pads = self._pads.get(layer_name)
        if not by_net or pads is None:
            return None
        shared = by_net.get(net_a, set()) & by_net.get(net_b, set())
        polys = [p for ref in shared for p in pads.get((ref, net), [])]
        return unary_union(polys) if polys else None

    def shared_pad_labels(self, layer_name: str, net_a: int, net_b: int, net: int) -> set[str]:
        """``REF.pin`` labels of the pads :meth:`shared_pad_union` unions (#8301)."""
        by_net = self._by_net.get(layer_name) or {}
        labels = self._labels.get(layer_name) or {}
        shared = by_net.get(net_a, set()) & by_net.get(net_b, set())
        return {lab for ref in shared for lab in labels.get((ref, net), [])}

    def footprint_pad_labels(self, layer_name: str, ref: str, net: int) -> list[str]:
        """Pad labels of footprint ``ref`` on ``net`` (#8301)."""
        return list((self._labels.get(layer_name) or {}).get((ref, net), []))

    def footprint_pad_polys(self, layer_name: str, ref: str, net: int) -> list[tuple[str, Any]]:
        """``(pad_number, polygon)`` per pad of footprint ``ref`` on ``net`` (#10317).

        The per-pad-pair decomposition keys rows on the pad numbers the
        operator's exception names, so the index keeps them alongside the
        polygons the per-net union erases.
        """
        nums = (self._numbers.get(layer_name) or {}).get((ref, net), [])
        polys = (self._pads.get(layer_name) or {}).get((ref, net), [])
        # Appended in lockstep by __init__, so the lists always match.
        return list(zip(nums, polys, strict=True))

    def shared_footprint_refs(self, layer_name: str, net_a: int, net_b: int) -> list[str]:
        """Sorted refdes of footprints with usable pads on both nets (#8301)."""
        by_net = self._by_net.get(layer_name) or {}
        pads = self._pads.get(layer_name) or {}
        return [
            ref
            for ref in sorted(by_net.get(net_a, set()) & by_net.get(net_b, set()))
            if pads.get((ref, net_a)) and pads.get((ref, net_b))
        ]

    def shared_footprint_pads(
        self, layer_name: str, net_a: int, net_b: int
    ) -> list[tuple[Any, Any]]:
        """Per-footprint ``(net_a pads, net_b pads)`` unions for footprints holding both nets.

        Empty when no footprint shares the pair on ``layer_name`` (#8232).
        """
        from shapely.ops import unary_union

        by_net = self._by_net.get(layer_name)
        pads = self._pads.get(layer_name)
        if not by_net or pads is None:
            return []
        out: list[tuple[Any, Any]] = []
        for ref in sorted(by_net.get(net_a, set()) & by_net.get(net_b, set())):
            a_polys = pads.get((ref, net_a), [])
            b_polys = pads.get((ref, net_b), [])
            if a_polys and b_polys:
                out.append((unary_union(a_polys), unary_union(b_polys)))
        return out


class _BoardApproach(NamedTuple):
    clearance: float
    creepage: float
    layer: str
    geoms: tuple[Any, Any]
    witness: dict[str, Any] | None
    via_floating: str | None


def _board_approaches_after_same_footprint(
    layer_unions: dict[str, dict[int, Any]],
    fp_index: _FootprintPadIndex,
    net_a: int,
    net_b: int,
    obstacles: list[Any],
    layer_items: dict[str, Labelled] | None = None,
    layer_islands: dict[str, list[tuple[Any, str]]] | None = None,
) -> Iterable[_BoardApproach]:
    """Yield board approaches with intra-package pad gaps excluded (#8232).

    Mask the sharing pads on each net in turn, preserving approaches to
    traces leaving the pads. Measure cross-footprint pairs explicitly since
    neither masked variant includes both pads of such a pair.
    """
    for layer_name, unions in layer_unions.items():
        geom_a = unions.get(net_a)
        geom_b = unions.get(net_b)
        if geom_a is None or geom_b is None:
            continue
        mask_a = fp_index.shared_pad_union(layer_name, net_a, net_b, net_a)
        mask_b = fp_index.shared_pad_union(layer_name, net_a, net_b, net_b)
        items = (layer_items or {}).get(layer_name, {})
        all_a = items.get(net_a, [])
        all_b = items.get(net_b, [])
        variants: list[tuple[Any, Any, Any, Any]] = []
        if mask_a is None and mask_b is None:
            # No footprint shares the pair here: the plain measurement is
            # already a board-level gap.
            variants.append((geom_a, geom_b, all_a, all_b))
        if mask_a is not None:
            drop = fp_index.shared_pad_labels(layer_name, net_a, net_b, net_a)
            variants.append(
                (geom_a.difference(mask_a), geom_b, [i for i in all_a if i[1] not in drop], all_b)
            )
        if mask_b is not None:
            drop = fp_index.shared_pad_labels(layer_name, net_a, net_b, net_b)
            variants.append(
                (geom_a, geom_b.difference(mask_b), all_a, [i for i in all_b if i[1] not in drop])
            )
        # Cross-footprint approaches (Ai vs Bj, i != j) lie in neither masked
        # variant when two or more footprints share the pair.
        sharing = fp_index.shared_footprint_pads(layer_name, net_a, net_b)
        refs = fp_index.shared_footprint_refs(layer_name, net_a, net_b)
        for i, (a_i, _b_i) in enumerate(sharing):
            for j, (_a_j, b_j) in enumerate(sharing):
                if i != j:
                    labs_a = set(fp_index.footprint_pad_labels(layer_name, refs[i], net_a))
                    labs_b = set(fp_index.footprint_pad_labels(layer_name, refs[j], net_b))
                    variants.append(
                        (
                            a_i,
                            b_j,
                            [it for it in all_a if it[1] in labs_a],
                            [it for it in all_b if it[1] in labs_b],
                        )
                    )
        for ga, gb, ia, ib in variants:
            if ga.is_empty or gb.is_empty:
                continue
            clearance, creepage = surface_path_length(ga, gb, obstacles, _bridged=True)
            # Floating-island hop (#8548): a net-0 conductor on the board path
            # must not let a same_footprint waiver hide a shorter bridged path.
            clearance, creepage, via = _island_hop(
                ga, gb, (layer_islands or {}).get(layer_name, ()), obstacles, clearance, creepage
            )
            yield _BoardApproach(
                clearance, creepage, layer_name, (ga, gb), _witness(ga, gb, ia, ib), via
            )


def _attach_zone_residual(
    layer_unions: dict[str, dict[int, Any]],
    zones: Sequence[Any],
    net_a: int,
    net_b: int,
    name_a: str,
    name_b: str,
    obstacles: list[Any],
    *,
    item_geoms: Callable[[str], dict[int, list[Any]]] | None = None,
    bound_mm: float = 0.0,
    layer_islands: dict[str, list[tuple[Any, str]]] | None = None,
) -> tuple[float | None, float | None, str | None, tuple[float, float] | None]:
    """Residual ``(clearance, creepage, layer, witness)`` outside the attach zones (#8028).

    On every layer the zones cover for BOTH nets, the zone bbox is clipped out
    of each net's copper and the pair is re-measured; the minimum over layers
    is returned.  ``creepage``/``clearance`` are ``None`` when no copper of one
    net remains outside the zone on any layer.

    Cross terms (#8292): the clipped measurement never sees one net's copper
    outside the zone against the other net's copper inside it.  When
    ``item_geoms`` (``layer -> {net: [copper items]}``) is given, every copper
    ITEM pair closer than ``bound_mm`` whose nearest points are NOT both inside
    one exempting zone is measured too -- the router's own per-item-pair rule
    (``board_pairwise_violations``), so an attach trace approaching its own
    pad (both witnesses in the zone) stays waived while a stub skimming the
    zone edge does not.
    """
    from shapely.geometry import box
    from shapely.ops import nearest_points, unary_union

    best: tuple[float, float, str, tuple[float, float]] | None = None
    min_clearance: float | None = None

    def _record(
        layer_name: str, clearance: float, creepage: float, wit: tuple[float, float]
    ) -> None:
        nonlocal best, min_clearance
        if min_clearance is None or clearance < min_clearance:
            min_clearance = clearance
        if best is None or creepage < best[1]:
            best = (clearance, creepage, layer_name, wit)

    for layer_name, unions in layer_unions.items():
        geom_a = unions.get(net_a)
        geom_b = unions.get(net_b)
        if geom_a is None or geom_b is None:
            continue
        boxes = [
            box(z.min_x, z.min_y, z.max_x, z.max_y)
            for z in zones
            if z.covers_layer(name_a, layer_name)
            and z.covers_layer(name_b, layer_name)
            and _norm_net_key(name_a) in z.net_names
            and _norm_net_key(name_b) in z.net_names
        ]
        islands_here = (layer_islands or {}).get(layer_name, ())
        if boxes:
            clip = unary_union(boxes)
            geom_a = geom_a.difference(clip)
            geom_b = geom_b.difference(clip)
        if not (geom_a.is_empty or geom_b.is_empty):
            clearance, creepage = surface_path_length(geom_a, geom_b, obstacles, _bridged=True)
            clearance, creepage, _via = _island_hop(
                geom_a, geom_b, islands_here, obstacles, clearance, creepage
            )
            pa, pb = nearest_points(geom_a, geom_b)
            _record(layer_name, clearance, creepage, ((pa.x + pb.x) / 2.0, (pa.y + pb.y) / 2.0))
        if item_geoms is None or not boxes:
            continue
        items = item_geoms(layer_name)
        for ia in items.get(net_a, ()):
            for ib in items.get(net_b, ()):
                pa, pb = nearest_points(ia, ib)
                clearance, creepage = surface_path_length(ia, ib, obstacles, _bridged=True)
                clearance, creepage, via = _island_hop(
                    ia, ib, islands_here, obstacles, clearance, creepage
                )
                if via is None:
                    # Direct gap binds: the zone exemption / bound filter apply.
                    if pa.distance(pb) >= bound_mm:
                        continue
                    if any(
                        z.exempts(pa.x, pa.y, name_a, name_b, layer_name)
                        and z.exempts(pb.x, pb.y, name_a, name_b, layer_name)
                        for z in zones
                    ):
                        continue
                elif min(creepage, clearance) >= bound_mm:
                    continue
                _record(layer_name, clearance, creepage, ((pa.x + pb.x) / 2.0, (pa.y + pb.y) / 2.0))
    if best is None:
        return None, None, None, None
    return min_clearance, best[1], best[2], best[3]


def _witness_in_attach_zone(
    geom_a: Any, geom_b: Any, zones: Sequence[Any], name_a: str, name_b: str, layer_name: str
) -> bool:
    """True when BOTH nearest points of the binding gap lie in one exempting zone."""
    from shapely.ops import nearest_points

    pa, pb = nearest_points(geom_a, geom_b)
    return any(
        z.exempts(pa.x, pa.y, name_a, name_b, layer_name)
        and z.exempts(pb.x, pb.y, name_a, name_b, layer_name)
        for z in zones
    )


# ---------------------------------------------------------------------------
# Edge.Cuts slot / board-edge geometry
# ---------------------------------------------------------------------------


def _edge_line_segments(pcb: PCB) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """All Edge.Cuts segments (outer boundary + interior slots/cutouts).

    :meth:`PCB.get_board_outline_segments` is the single owner: it already
    carries the ``gr_poly`` boundaries (closed into rings) and the
    tessellated ``gr_curve`` chains alongside the parsed
    ``gr_line``/``gr_arc``/``gr_rect`` segments -- re-deriving the poly
    chains here would duplicate every edge.
    """
    return list(pcb.get_board_outline_segments())


def _edge_faces(pcb: PCB) -> list[Any]:
    """Polygonize all Edge.Cuts linework into faces (empty when it will not close).

    The largest-area face is the board body; interior rings of that face and
    standalone interior faces are milled voids.  Shared by the slot-obstacle
    derivation and the cross-face outline rim (#9704).
    """
    if not has_shapely():
        return []
    from shapely.geometry import LineString
    from shapely.ops import polygonize, unary_union

    raw_segments = _edge_line_segments(pcb)
    lines = [LineString([a, b]) for a, b in raw_segments if math.dist(a, b) > _EPS]
    if not lines:
        return []
    return list(polygonize(unary_union(lines)))


def board_slot_obstacles(pcb: PCB) -> list[Any]:
    """Return shapely polygons for interior Edge.Cuts slots / cutouts.

    The Edge.Cuts linework is polygonized; the largest-area face is the board
    body, and every interior ring (hole) of that face is a milled void that
    can lengthen a surface path.  Standalone interior faces (a slot drawn as
    its own closed loop) are also returned.  Returns ``[]`` when shapely is
    unavailable or no interior geometry exists.
    """
    from shapely.geometry import Polygon

    faces = _edge_faces(pcb)
    if not faces:
        return []

    # Largest face is the board body; its interior rings are the cutouts.
    board = max(faces, key=lambda f: f.area)
    obstacles: list[Any] = []
    for ring in board.interiors:
        poly = Polygon(ring)
        if poly.area > _EPS:
            obstacles.append(poly)

    # A slot drawn as an independent closed loop polygonizes to its own small
    # face that is spatially inside the board body -- include those too.
    for face in faces:
        if face is board:
            continue
        if board.contains(face.representative_point()):
            obstacles.append(face)

    return obstacles


def board_edge_geometry(pcb: PCB) -> Any | None:
    """A shapely geometry of all Edge.Cuts linework, for edge-distance."""
    if not has_shapely():
        return None
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    lines = [LineString([a, b]) for a, b in _edge_line_segments(pcb) if math.dist(a, b) > _EPS]
    if not lines:
        return None
    return unary_union(lines)


def _classified_rings(edge_geometry: Any) -> list[tuple[str, str, Any]] | None:
    """Closed Edge.Cuts rings as ``(role, contour_id, ring)``, or ``None``.

    A dangling stroke or branched contour leaves the physical profile uncertain
    (``None``). The distance gate still uses its original full linework.

    Nesting depth decides a ring's role: even depth (0, 2, ...) is a board
    exterior -- including a separate body sitting inside a window -- while odd
    depth (1, 3, ...) is a slot/window rim (``interior_contour``). This is
    independent of contour winding or area. A lone exterior ring is identified
    as ``perimeter``; with several exterior bodies each is ``exterior@(x,y)``.
    Interior rings are ``cutout@(x,y)`` (bounds centre, as ``_cross_face_rims``).
    Contours sharing a rounded centre and role get a geometry-ordered suffix.
    """
    from shapely.geometry import Polygon
    from shapely.ops import linemerge

    if edge_geometry is None or edge_geometry.is_empty:
        return None
    merged = (
        linemerge(edge_geometry) if edge_geometry.geom_type == "MultiLineString" else edge_geometry
    )
    rings = list(merged.geoms) if merged.geom_type == "MultiLineString" else [merged]
    if not all(ring.is_ring for ring in rings):
        return None
    polys = [Polygon(ring) for ring in rings]
    roles: list[str] = []
    for i, p in enumerate(polys):
        depth = sum(1 for j, q in enumerate(polys) if j != i and q.contains(p))
        roles.append("external_perimeter" if depth % 2 == 0 else "interior_contour")
    n_exterior = roles.count("external_perimeter")
    out: list[tuple[str, str, Any]] = []
    indices_by_id: dict[str, list[int]] = {}
    for index, (role, ring) in enumerate(zip(roles, rings, strict=True)):
        minx, miny, maxx, maxy = ring.bounds
        centre = f"@({(minx + maxx) / 2:.1f},{(miny + maxy) / 2:.1f})"
        if role == "interior_contour":
            cid = f"cutout{centre}"
        else:
            cid = "perimeter" if n_exterior == 1 else f"exterior{centre}"
        out.append((role, cid, ring))
        indices_by_id.setdefault(cid, []).append(index)

    for cid, indices in indices_by_id.items():
        if len(indices) == 1:
            continue
        # Bounds distinguish concentric contours. The canonical polygon breaks
        # ties independently of the first vertex or direction of the linework.
        ordered = sorted(indices, key=lambda i: (polys[i].bounds, polys[i].normalize().wkb))
        for ordinal, index in enumerate(ordered, start=1):
            out[index] = (roles[index], f"{cid}#{ordinal}", rings[index])
    return out


def _external_perimeter(edge_geometry: Any) -> Any | None:
    """Exterior of the closed profile(s), for attribution of an all-Edge.Cuts witness."""
    from shapely.ops import unary_union

    classified = _classified_rings(edge_geometry)
    if not classified:
        return None
    keep = [ring for role, _cid, ring in classified if role == "external_perimeter"]
    return unary_union(keep) if keep else None


# ---------------------------------------------------------------------------
# Routed-edge tolerance: contracted external perimeter (Issue #10929)
# ---------------------------------------------------------------------------


#: How an inward edge displacement was derived (Issue #10929).
#: ``full_dimensional_tolerance_inward`` treats the whole published ``±T``
#: overall board dimension tolerance as an inward shift of the routed edge --
#: a screening assumption, since the figure bounds board size, not
#: copper-to-outline registration.  ``documented_registration_guarantee`` uses
#: a copper-to-profile registration the fabricator documented for the order.
OUTLINE_DISPLACEMENT_ASSUMPTIONS: tuple[str, ...] = (
    "full_dimensional_tolerance_inward",
    "documented_registration_guarantee",
)

#: Where the resolved displacement figure was declared (Issue #10929): the fab's
#: capability page (profile YAML), the ``--order`` sidecar, or ``project.kct``.
OUTLINE_UNCERTAINTY_BASES: tuple[str, ...] = (
    "capability_page",
    "order_confirmed",
    "project_declared",
)


@dataclass(frozen=True)
class OutlineUncertainty:
    """Resolved edge-position uncertainty for conductor-to-perimeter screening.

    Three concepts the supplier keeps apart stay apart here (Issue #10929):

    * ``process`` -- the ordered outline process (``cnc_regular``,
      ``cnc_precision``, ``vcut``).
    * ``dimensional_tolerance_mm`` -- the supplier's published overall
      board dimension ``±T`` for that process, or ``None`` when the profile
      records none.  It is not a registration specification.
    * ``displacement_assumption`` -- how a figure became the
      ``inward_displacement_mm`` the external Edge.Cuts profile is contracted
      by: the whole ``±T`` taken inward (``inward == T``), or a documented
      registration guarantee that supersedes it.

    ``basis`` / ``source`` / ``retrieved`` cite the displacement figure;
    ``retrieved`` is ``None`` only for a ``project_declared`` registration,
    which ``project.kct`` records without a retrieval date.
    """

    process: str
    displacement_assumption: str
    inward_displacement_mm: float
    basis: str
    source: str
    retrieved: str | None = None
    dimensional_tolerance_mm: float | None = None

    def __post_init__(self) -> None:
        """Reject an inconsistent or unattributed resolution (fail closed)."""
        from kicad_tools.manufacturers.base import (
            OUTLINE_PROCESSES,
            OUTLINE_TOLERANCE_BASES,
        )

        where = f"outline uncertainty for {self.process!r}"
        if self.process not in OUTLINE_PROCESSES:
            raise ValueError(
                f"outline process must be one of {', '.join(OUTLINE_PROCESSES)}, "
                f"got {self.process!r}"
            )
        if self.displacement_assumption not in OUTLINE_DISPLACEMENT_ASSUMPTIONS:
            raise ValueError(
                f"{where}: displacement_assumption must be one of "
                f"{', '.join(OUTLINE_DISPLACEMENT_ASSUMPTIONS)}, got {self.displacement_assumption!r}"
            )
        if self.basis not in (*OUTLINE_TOLERANCE_BASES, "project_declared"):
            raise ValueError(
                f"{where}: basis must be one of {', '.join(OUTLINE_UNCERTAINTY_BASES)}, "
                f"got {self.basis!r}"
            )
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError(f"{where}: missing non-empty 'source'")

        def _finite(name: str) -> float:
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{where}: {name!r} must be a finite nonnegative number")
            return float(value)

        _finite("inward_displacement_mm")
        if self.dimensional_tolerance_mm is not None:
            _finite("dimensional_tolerance_mm")
        if self.displacement_assumption == "full_dimensional_tolerance_inward":
            if self.dimensional_tolerance_mm is None or not math.isclose(
                float(self.dimensional_tolerance_mm),
                float(self.inward_displacement_mm),
                rel_tol=1e-12,
                abs_tol=1e-12,
            ):
                raise ValueError(
                    f"{where}: the whole dimensional tolerance is taken inward, so "
                    "inward_displacement_mm must equal dimensional_tolerance_mm"
                )
        if self.basis == "project_declared":
            if self.displacement_assumption != "documented_registration_guarantee":
                raise ValueError(
                    f"{where}: project.kct may only declare a documented registration guarantee"
                )
            return
        if (
            not isinstance(self.retrieved, str)
            or date.fromisoformat(self.retrieved).isoformat() != self.retrieved
        ):
            raise ValueError(f"{where}: retrieved must be a YYYY-MM-DD date")
        if (
            self.displacement_assumption == "documented_registration_guarantee"
            and self.basis == "capability_page"
        ):
            raise ValueError(
                f"{where}: a registration guarantee is an order confirmation, never a "
                "capability-page figure"
            )

    def describe(self) -> str:
        """The process, published figure and conversion, concisely, for reports."""
        published = (
            f"±{self.dimensional_tolerance_mm:g} mm published"
            if self.dimensional_tolerance_mm is not None
            else "no published figure"
        )
        if self.displacement_assumption == "documented_registration_guarantee":
            conversion = "documented registration guarantee"
        else:
            conversion = "full dimensional tolerance taken inward"
        return (
            f"{self.process}: {published}, {self.inward_displacement_mm:g} mm inward "
            f"({conversion}; {self.basis.replace('_', ' ')}: {self.source}"
            + (f", retrieved {self.retrieved})" if self.retrieved else ")")
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the three concepts, the displacement and its provenance."""
        return {
            "process": self.process,
            "dimensional_tolerance_mm": self.dimensional_tolerance_mm,
            "displacement_assumption": self.displacement_assumption,
            "inward_displacement_mm": self.inward_displacement_mm,
            "basis": self.basis,
            "source": self.source,
            "retrieved": self.retrieved,
        }


_OUTLINE_PROJECT_KEYS = (
    "outline_process",
    "copper_to_profile_registration_mm",
    "copper_to_profile_registration_source",
)


def _project_outline_uncertainty(pcb_path: Path) -> dict[str, Any] | None:
    """Read the board's project outline declaration from ``project.kct``.

    Returns the declared ``requirements.manufacturing`` keys
    ``outline_process``, ``copper_to_profile_registration_mm``,
    ``copper_to_profile_registration_source`` and ``target_fab`` that are set,
    or ``None`` when no spec governs ``pcb_path`` or none of them is declared.
    The outline fields are validated the way ``_project_order_thickness``
    validates the purchasing field, and only for the board the spec names.
    """
    from kicad_tools.spec import ManufacturingRequirements, ProjectArtifacts
    from kicad_tools.spec.parser import load_spec_data
    from kicad_tools.sync.discover import pcb_matches_artifacts
    from kicad_tools.validate.spec_conformance import find_project_kct

    pcb_path = pcb_path.resolve()
    spec_path = find_project_kct(pcb_path)
    if spec_path is None:
        return None
    try:
        data = load_spec_data(spec_path)
        requirements = data.get("requirements")
        manufacturing = (
            requirements.get("manufacturing") if isinstance(requirements, dict) else None
        )
        if not isinstance(manufacturing, dict):
            return None
        declared = {
            key: manufacturing[key]
            for key in (*_OUTLINE_PROJECT_KEYS, "target_fab")
            if manufacturing.get(key) is not None
        }
        if not declared:
            return None
        project = data.get("project")
        paths = project.get("artifacts") if isinstance(project, dict) else None
        if paths is not None:
            artifacts = ProjectArtifacts.model_validate(paths)
            if not pcb_matches_artifacts(pcb_path, spec_path, artifacts):
                return None
        outline = {key: declared[key] for key in _OUTLINE_PROJECT_KEYS if key in declared}
        if outline:
            ManufacturingRequirements.model_validate(outline)
        return declared
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Cannot read requirements.manufacturing outline fields from {spec_path}: {exc}"
        ) from exc


def resolve_outline_uncertainty(
    manufacturer: str,
    *,
    order: Mapping[str, Any] | None = None,
    process: str | None = None,
    pcb_path: Path | None = None,
    project: Mapping[str, Any] | None = None,
    default_process: str | None = None,
) -> OutlineUncertainty | None:
    """Resolve the edge-position uncertainty for a conductor-to-perimeter screen.

    The ordered ``process`` is the first of ``order["outline_process"]``, the
    CLI ``process``, the project's ``outline_process`` and ``default_process``
    that is not ``None``; with none of them the census is artwork-only and
    ``None`` is returned.  ``project`` is a pre-read
    :func:`_project_outline_uncertainty` result; without it the spec governing
    ``pcb_path`` is read.

    The displacement figure is the first of an order-confirmed registration
    guarantee (``order["copper_to_profile_registration_mm"]`` with its
    ``..._source``), an order-confirmed tolerance (``order["outline_tolerance_mm"]``),
    the project's ``copper_to_profile_registration_mm``, and the manufacturer
    profile's published ``outline_tolerances`` figure for the process.  A
    process with no figure fails closed rather than screening against nothing.
    """
    from kicad_tools.manufacturers import get_profile
    from kicad_tools.manufacturers.base import OUTLINE_PROCESSES, load_outline_tolerances

    order = order or {}
    declared = (
        _project_outline_uncertainty(pcb_path)
        if project is None and pcb_path is not None
        else project
    ) or {}
    for label, name in (("order", order.get("outline_process")), ("--outline-process", process)):
        if name is not None and name not in OUTLINE_PROCESSES:
            raise ValueError(
                f"outline process must be one of {', '.join(OUTLINE_PROCESSES)}, got {name!r} ({label})"
            )
    name = (
        order.get("outline_process")
        or process
        or declared.get("outline_process")
        or default_process
    )
    if name is None:
        return None
    profile_id = get_profile(manufacturer).id
    published = load_outline_tolerances(profile_id.replace("-", "_")) or {}
    entry = published.get(name)
    published_mm = entry.dimensional_tolerance_mm if entry is not None else None

    def _figure(value: Any, field: str) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"{field} must be a finite nonnegative number of millimetres")
        return float(value)

    def _text(value: Any) -> str:
        # A missing or non-string citation becomes the empty string, which
        # ``OutlineUncertainty.__post_init__`` rejects as missing provenance.
        return value if isinstance(value, str) else ""

    registration = order.get("copper_to_profile_registration_mm")
    tolerance = order.get("outline_tolerance_mm")
    if registration is not None and tolerance is not None:
        raise ValueError(
            "The order sets only one of copper_to_profile_registration_mm and outline_tolerance_mm"
        )
    if registration is not None:
        return OutlineUncertainty(
            process=name,
            displacement_assumption="documented_registration_guarantee",
            inward_displacement_mm=_figure(registration, "copper_to_profile_registration_mm"),
            dimensional_tolerance_mm=published_mm,
            basis="order_confirmed",
            source=_text(order.get("copper_to_profile_registration_source")),
            retrieved=order.get("retrieved"),
        )
    if tolerance is not None:
        figure = _figure(tolerance, "outline_tolerance_mm")
        return OutlineUncertainty(
            process=name,
            displacement_assumption="full_dimensional_tolerance_inward",
            inward_displacement_mm=figure,
            dimensional_tolerance_mm=figure,
            basis="order_confirmed",
            source=_text(order.get("source")),
            retrieved=order.get("retrieved"),
        )
    declared_registration = declared.get("copper_to_profile_registration_mm")
    if declared_registration is not None:
        return OutlineUncertainty(
            process=name,
            displacement_assumption="documented_registration_guarantee",
            inward_displacement_mm=_figure(
                declared_registration, "copper_to_profile_registration_mm"
            ),
            dimensional_tolerance_mm=published_mm,
            basis="project_declared",
            source=_text(declared.get("copper_to_profile_registration_source")),
            retrieved=None,
        )
    if entry is None:
        raise ValueError(
            f"No verified outline tolerance for {profile_id} process {name!r}. Supply --order "
            "or declare requirements.manufacturing.copper_to_profile_registration_mm in project.kct"
        )
    return OutlineUncertainty(
        process=name,
        displacement_assumption="full_dimensional_tolerance_inward",
        inward_displacement_mm=entry.dimensional_tolerance_mm,
        dimensional_tolerance_mm=entry.dimensional_tolerance_mm,
        basis=entry.basis,
        source=entry.source,
        retrieved=entry.retrieved,
    )


def _contracted_perimeter(edge_geometry: Any, inward_mm: float) -> tuple[Any, Any] | None:
    """External Edge.Cuts profiles contracted inward by ``inward_mm``, or ``None``.

    Returns ``(body, rings)``: the contracted board material (used to detect
    copper outside it) and the contracted external rings alone (the only
    boundary spacing is measured to -- a window cut around a nested board is
    not part of it, though it bounds ``body``).

    Every ``external_perimeter`` ring of :func:`_classified_rings` is filled
    and inset with mitred corners.  ``interior_contour`` rings -- milled slots
    and cutouts -- are left at their artwork geometry: they are neither
    contracted (which would widen them into the board) nor allowed to stand in
    for the outer profile.  ``None`` when the linework does not close into
    simple rings or no exterior survives, so the caller fails closed instead
    of guessing an inward normal.
    """
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    classified = _classified_rings(edge_geometry)
    if not classified:
        return None
    exteriors = [Polygon(ring) for role, _cid, ring in classified if role == "external_perimeter"]
    interiors = [Polygon(ring) for role, _cid, ring in classified if role == "interior_contour"]
    bodies = []
    ring_lines = []
    for exterior in exteriors:
        body = exterior.buffer(-inward_mm, join_style="mitre")
        if not body.is_empty:
            ring_lines.append(body.boundary)
        # A window that holds a separate exterior body (a board inside a panel
        # frame) is not board material: leave it out of the surrounding body so
        # the union cannot absorb the nested board into the frame and hide its
        # own contracted edge.  Plain slots and cutouts stay obstacles, as above.
        for window in interiors:
            if exterior.contains(window) and any(window.contains(other) for other in exteriors):
                body = body.difference(window)
        if not body.is_empty:
            bodies.append(body)
    contracted = unary_union(bodies)
    if contracted.is_empty:
        return None
    return contracted, unary_union(ring_lines)


def _obstacles_within(obstacles: Sequence[Any], region: Any) -> list[Any]:
    """The slot obstacles clipped to ``region`` (the contracted board body)."""
    clipped: list[Any] = []
    for obstacle in obstacles:
        part = obstacle.intersection(region)
        parts = getattr(part, "geoms", (part,))
        clipped.extend(p for p in parts if p.area > _EPS)
    return clipped


#: Witness label for the B side of a contracted-perimeter witness.
_CONTRACTED_EDGE_LABEL = "Edge.Cuts (contracted perimeter)"


def _contracted_edge_measurement(
    hv_all: Any,
    hv_items: Sequence[tuple[Any, str]],
    contracted: Any | None,
    obstacles: Sequence[Any],
    exterior_rings: Any | None = None,
    *,
    req_creepage: float,
    req_clearance: float | None,
) -> dict[str, Any]:
    """Conductor spacing to the contracted external perimeter, failing closed.

    Without a contracted perimeter (unclosed or unclassified linework) the
    spacing is ``0.0`` and fails.  Copper that reaches past the contracted
    profile also reports ``0.0`` -- never a positive distance measured back
    out to the ring.  Otherwise the straight clearance is the distance to the
    contracted profile and the creepage is the surface path around any
    intervening slot at its artwork geometry.  ``req_creepage`` is the row's
    governing creepage bound and ``req_clearance`` its derived clearance bound
    (``None`` when none applies).
    """
    if contracted is None:
        return {
            "clearance_mm": 0.0,
            "creepage_mm": 0.0,
            "margin_mm": -req_creepage,
            "pass": False,
            "witness": None,
            "note": (
                "Edge.Cuts linework does not close into simple rings; the external "
                "perimeter cannot be contracted, so the contracted spacing is unknown"
            ),
        }
    target = exterior_rings if exterior_rings is not None else contracted.boundary
    witness = _witness(hv_all, target, hv_items, _CONTRACTED_EDGE_LABEL)
    note = None
    if hv_all.covered_by(contracted):
        clearance, creepage = surface_path_length(hv_all, target, list(obstacles), _bridged=True)
    else:
        clearance = creepage = 0.0
        note = "copper crosses the contracted external perimeter"
    passed = creepage >= req_creepage - _PASS_TOLERANCE and (
        req_clearance is None or clearance >= req_clearance - _PASS_TOLERANCE
    )
    block: dict[str, Any] = {
        "clearance_mm": clearance,
        "creepage_mm": creepage,
        "margin_mm": creepage - req_creepage,
        "pass": passed,
        "witness": witness,
    }
    if note is not None:
        block["note"] = note
    return block


def _contracted_dict(block: Mapping[str, Any]) -> dict[str, Any]:
    """Round a contracted-perimeter block for JSON output."""
    out: dict[str, Any] = {
        "clearance_mm": round(float(block["clearance_mm"]), 4),
        "creepage_mm": round(float(block["creepage_mm"]), 4),
        "margin_mm": round(float(block["margin_mm"]), 4),
        "pass": bool(block["pass"]),
    }
    witness = block.get("witness")
    if witness is not None:
        out["witness"] = {
            "point_a_mm": [round(v, 4) for v in witness["point_a_mm"]],
            "point_b_mm": [round(v, 4) for v in witness["point_b_mm"]],
            "item_a": witness["item_a"],
            "item_b": witness["item_b"],
        }
    else:
        out["witness"] = None
    if block.get("note") is not None:
        out["note"] = block["note"]
    return out


# ---------------------------------------------------------------------------
# Cross-face bore / edge rims (#9704)
# ---------------------------------------------------------------------------


class BoardThicknessError(ValueError):
    """A cross-face measurement needs a valid finished board thickness."""

    def __init__(self, message: str, declarations_mm: dict[str, float] | None = None):
        super().__init__(message)
        self.declarations_mm = declarations_mm


def _project_order_thickness(pcb_path: Path) -> float | None:
    """Read the nominal order thickness for the board under consideration."""
    from kicad_tools.spec import ManufacturingRequirements, ProjectArtifacts
    from kicad_tools.spec.parser import load_spec_data
    from kicad_tools.sync.discover import pcb_matches_artifacts
    from kicad_tools.validate.spec_conformance import find_project_kct

    pcb_path = pcb_path.resolve()
    spec_path = find_project_kct(pcb_path)
    if spec_path is None:
        return None
    try:
        data = load_spec_data(spec_path)
        # A partial or older project can omit this key. Validate only the
        # purchasing fields, and only for the board to which they apply.
        requirements = data.get("requirements")
        manufacturing = (
            requirements.get("manufacturing") if isinstance(requirements, dict) else None
        )
        if not isinstance(manufacturing, dict) or manufacturing.get("order_thickness_mm") is None:
            return None
        project = data.get("project")
        paths = project.get("artifacts") if isinstance(project, dict) else None
        if paths is not None:
            artifacts = ProjectArtifacts.model_validate(paths)
            if not pcb_matches_artifacts(pcb_path, spec_path, artifacts):
                return None
        purchase = ManufacturingRequirements.model_validate(
            {"order_thickness_mm": manufacturing["order_thickness_mm"]}
        )
        return purchase.order_thickness_mm
    except (OSError, ValueError) as exc:
        raise BoardThicknessError(
            f"Cannot read requirements.manufacturing.order_thickness_mm from {spec_path}: {exc}"
        ) from exc


def _board_thickness_mm(
    pcb: PCB, order_thickness_mm: float | None
) -> tuple[float | None, str, dict[str, float]]:
    """Resolve finished thickness and retain any disagreement between CAD declarations."""
    stackup = getattr(getattr(pcb, "setup", None), "stackup", None) or []
    total = sum(float(getattr(stratum, "thickness", 0.0) or 0.0) for stratum in stackup)
    general = getattr(pcb, "general_thickness", None)
    has_stackup = math.isfinite(total) and total > 0.0
    conflict: dict[str, float] = {}
    if general is not None and (not math.isfinite(general) or general <= 0):
        general = None
    if (
        general is not None
        and has_stackup
        and not math.isclose(total, general, rel_tol=1e-12, abs_tol=1e-12)
    ):
        conflict = {"general": general, "stackup": round(total, 9)}
    if order_thickness_mm is not None:
        return order_thickness_mm, "order", conflict
    if conflict:
        return None, "unresolved", conflict
    if has_stackup:
        return total, "stackup", conflict
    if general is not None:
        return general, "general", conflict
    return _DEFAULT_BOARD_THICKNESS_MM, "default", conflict


def _npth_bore_rims(pcb: PCB) -> list[tuple[Any, str]]:
    """Rim rings of non-plated bores (NPTH / mounting holes), labelled ``REF.pin``.

    The wall of a non-plated through hole is an insulating surface joining the
    two board faces, so its rim is a cross-face path node (#9704).  Bare
    mounting holes and annular-ring NPTHs both qualify (the ring does not
    plate the wall); plated barrels (THT pads, vias) do not -- a conductive
    barrel is the #8548 island-hop domain, not an insulating surface.  An oval
    drill (``drill_size``) becomes a stadium rim rotated by the pad's absolute
    angle; a circular drill a polygonal ring fine enough that the chord error
    stays sub-micron at bore scales.
    """
    if not has_shapely():
        return []
    from shapely.affinity import rotate as _rotate  # type: ignore[import-untyped]
    from shapely.geometry import LineString, Point

    from kicad_tools.validate.rules.clearance import _transform_pad_position

    rims: list[tuple[Any, str]] = []
    for fp in pcb.footprints:
        for pad in fp.pads:
            if getattr(pad, "type", "") != "np_thru_hole":
                continue
            drill = float(getattr(pad, "drill", 0.0) or 0.0)
            oval = getattr(pad, "drill_size", None)
            cx, cy = _transform_pad_position(pad, fp)
            label = _pad_label(fp, pad)
            if oval and min(oval) > 0.0:
                major, minor = max(oval), min(oval)
                half = (major - minor) / 2.0
                focus = LineString([(cx - half, cy), (cx + half, cy)])
                focus = _rotate(focus, -(getattr(pad, "rotation", 0.0) or 0.0), origin=(cx, cy))
                rims.append((focus.buffer(minor / 2.0, quad_segs=64).exterior, label))
            elif drill > 0.0:
                rims.append((Point(cx, cy).buffer(drill / 2.0, quad_segs=64).boundary, label))
    return rims


def _board_outline_ring(pcb: PCB) -> Any | None:
    """Exterior ring of the board body (largest Edge.Cuts face), else ``None``.

    The board edge wall is an insulating surface joining the two faces, so the
    outline is one more cross-face rim (#9704).
    """
    faces = _edge_faces(pcb)
    if not faces:
        return None
    return max(faces, key=lambda f: f.area).exterior


def _cross_face_rims(pcb: PCB, obstacles: list[Any]) -> list[tuple[Any, str, bool]]:
    """All rims a cross-face surface path can descend (#9704).

    Entries are ``(ring, label, joint)``.  Non-plated bore rims (``REF.pin``)
    use the standard's hole construction -- each face's surface distance to
    the hole edge, independently minimised, plus the depth -- so ``joint`` is
    ``False``.  Milled-slot rims (``slot@(x,y)``) and the board outline
    (``Edge.Cuts``) are crossed at a single wall point, so their candidate is
    minimised jointly over that point (``joint`` ``True``); independent
    per-face minima would let the path teleport along the wall -- on the
    #9704 Evidence board a phantom outline path (3.45 mm) would mask the bore
    path (3.75 mm) the issue is about.
    """
    rims: list[tuple[Any, str, bool]] = [(r, lbl, False) for r, lbl in _npth_bore_rims(pcb)]
    for obs in obstacles:
        minx, miny, maxx, maxy = obs.bounds
        rims.append((obs.exterior, f"slot@({(minx + maxx) / 2:.1f},{(miny + maxy) / 2:.1f})", True))
    outline = _board_outline_ring(pcb)
    if outline is not None:
        rims.append((outline, "Edge.Cuts", True))
    return rims


def _min_sum_via_ring(geom_a: Any, geom_b: Any, ring: Any) -> float:
    """``min`` over points ``p`` on ``ring`` of ``d(geom_a, p) + d(p, geom_b)``.

    The joint single-wall-point construction for slot / outline cross-face
    paths (#9704): the wall is entered and left at the same point, so the two
    in-plane legs share it.  The ring is sampled at ~0.05 mm (capped), far
    below the gate's pass tolerance; the legs are straight-line, so an
    intervening slot understates the path -- the conservative direction.
    Returns ``inf`` for an empty ring.
    """
    import numpy as np
    import shapely  # type: ignore[import-untyped]

    segs = _boundary_segments(ring)
    if segs.shape[0] == 0:
        return math.inf
    lengths = np.hypot(*(segs[:, 1, :] - segs[:, 0, :]).T)
    total = float(lengths.sum())
    if total <= 0.0:
        return math.inf
    budget = max(64, min(20000, int(total / 0.05)))
    chunks = []
    spent = 0
    for (a, b), seg_len in zip(segs, lengths, strict=True):
        if seg_len <= _EPS:
            continue
        m = max(1, int(round(budget * seg_len / total)))
        t = np.linspace(0.0, 1.0, m + 1)
        chunks.append(a + t[:, None] * (b - a))
        spent += m + 1
        if spent >= 20000:
            break
    if not chunks:
        return math.inf
    pts = shapely.points(np.unique(np.concatenate(chunks), axis=0))
    shapely.prepare(geom_a)
    shapely.prepare(geom_b)
    return float(np.min(shapely.distance(pts, geom_a) + shapely.distance(pts, geom_b)))


# ---------------------------------------------------------------------------
# Core surface-path (creepage) computation
# ---------------------------------------------------------------------------


def _crosses_any_obstacle(line: Any, obstacles: list[Any]) -> bool:
    """True when ``line`` passes through the interior of any obstacle."""
    for obs in obstacles:
        interior = obs.buffer(-_INTERIOR_SHRINK)
        if interior.is_empty:
            continue
        crossing = line.intersection(interior)
        if not crossing.is_empty and getattr(crossing, "length", 0.0) > _EPS:
            return True
    return False


def _flatten_polygons(geoms: list[Any]) -> list[Any]:
    """Explode multi-part geometries into their non-empty ``Polygon`` parts."""
    out: list[Any] = []
    for g in geoms:
        if g is None or g.is_empty:
            continue
        if hasattr(g, "geoms"):
            out.extend(_flatten_polygons(list(g.geoms)))
        elif g.geom_type == "Polygon":
            out.append(g)
    return out


def _bridge_narrow_cutouts(obstacles: list[Any], dimension_x_mm: float) -> list[Any]:
    """Drop cutout parts narrower than ``dimension_x_mm`` (IEC 60664-1 dim. X).

    A groove narrower than X is not followed by the creepage path; it is
    measured straight across.  The morphological opening by a disc of diameter
    X (round-joined erosion then dilation by X/2) keeps only the material in
    which an X-diameter disc fits, so every narrow part -- stubs, tapers,
    wedges, necks -- is dropped and the creepage path crosses it.  The small
    ``eps`` keeps a slot exactly X wide counted as a groove (not bridged).

    Round joins are deliberate: a mitre join would regrow sharp corners from
    the eroded vertices and keep material where no X-disc fits, overstating
    creepage.  The cost is that slot corners sharper than radius X/2 are
    rounded, which can only shorten the measured path (understating creepage
    is the conservative direction).  Clipping back to the source obstacle keeps
    the opening anti-extensive, so it can only remove parts, never grow a slot.
    """
    if dimension_x_mm <= 0.0 or not obstacles:
        return list(obstacles)

    r = dimension_x_mm / 2.0 - 1e-4
    opened = [
        obs.buffer(-r, quad_segs=_BRIDGE_QUAD_SEGS)
        .buffer(r, quad_segs=_BRIDGE_QUAD_SEGS)
        .intersection(obs)
        for obs in obstacles
    ]
    return _flatten_polygons(opened)


def _boundary_segments(geom: Any) -> Any:
    """Every boundary segment of ``geom`` as an ``(S, 2, 2)`` float array.

    Walks multi-part geometries and collections; a polygon contributes its
    exterior and hole rings, a line its own segments, and a point one
    zero-length segment (so it still acts as a candidate endpoint).
    """
    import numpy as np

    rings: list[Any] = []

    def _walk(g: Any) -> None:
        if g is None or g.is_empty:
            return
        gt = g.geom_type
        if gt == "Polygon":
            rings.append(np.asarray(g.exterior.coords, dtype=float)[:, :2])
            for hole in g.interiors:
                rings.append(np.asarray(hole.coords, dtype=float)[:, :2])
        elif gt in ("LineString", "LinearRing"):
            rings.append(np.asarray(g.coords, dtype=float)[:, :2])
        elif gt == "Point":
            pt = np.asarray(g.coords, dtype=float)[:, :2]
            rings.append(np.vstack([pt, pt]))
        elif hasattr(g, "geoms"):
            for part in g.geoms:
                _walk(part)

    _walk(geom)
    segs = [np.stack([r[:-1], r[1:]], axis=1) for r in rings if len(r) >= 2]
    if not segs:
        return np.zeros((0, 2, 2), dtype=float)
    return np.concatenate(segs, axis=0)


def _feet_on_segments(points: Any, segs: Any) -> Any:
    """Closest point on each segment for each point: ``(P, S, 2)`` array."""
    import numpy as np

    a = segs[None, :, 0, :]
    ab = segs[None, :, 1, :] - a
    ap = points[:, None, :] - a
    len2 = (ab * ab).sum(-1)
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(len2 > 0.0, (ap * ab).sum(-1) / np.where(len2 > 0.0, len2, 1.0), 0.0)
    t = np.clip(t, 0.0, 1.0)
    return a + t[..., None] * ab


def _obstacle_interiors(obstacles: list[Any]) -> list[Any]:
    """Slightly shrunk obstacle interiors used by the admissibility test."""
    out = []
    for obs in obstacles:
        interior = obs.buffer(-_INTERIOR_SHRINK)
        if not interior.is_empty:
            out.append(interior)
    return out


def _first_admissible(
    lengths: Any, starts: Any, ends: Any, interiors: list[Any], bound: float
) -> float:
    """Shortest candidate segment (``< bound``) not crossing any obstacle interior.

    Candidates are tested in ascending length order, in vectorised batches, so
    the typical case (the shortest candidate is visible) costs one batch.
    Returns ``inf`` when no candidate under ``bound`` is admissible.
    """
    import numpy as np
    import shapely

    keep = np.nonzero(lengths < bound)[0]
    if keep.size == 0:
        return math.inf
    order = keep[np.argsort(lengths[keep], kind="stable")]
    if not interiors:
        return float(lengths[order[0]])
    for interior in interiors:
        shapely.prepare(interior)  # in-place and idempotent; speeds the intersects
    # Small first batch keeps the common "shortest candidate is visible" case
    # cheap; the batch then grows so a fully occluded pair (slot past both
    # copper ends) stays linear in the candidate count.  The interiors are
    # already shrunk by _INTERIOR_SHRINK, so a line running along a slot
    # boundary does not intersect them and a plain predicate is enough.
    lo, batch = 0, 64
    while lo < order.size:
        idx = order[lo : lo + batch]
        lo += batch
        batch = min(batch * 8, 65536)
        lines = shapely.linestrings(np.stack([starts[idx], ends[idx]], axis=1))
        ok = np.ones(idx.size, dtype=bool)
        for interior in interiors:
            ok &= ~shapely.intersects(interior, lines)
        if ok.any():
            return float(lengths[idx[int(np.argmax(ok))]])
    return math.inf


def _visible_seed_lengths(nodes: Any, starts: Any, interiors: list[Any]) -> Any:
    """Select the shortest visible candidate for each row of slot vertices."""
    import numpy as np
    import shapely

    delta = starts - nodes[:, None, :]
    lengths = np.hypot(delta[..., 0], delta[..., 1])
    if not interiors:
        return np.fmin.reduce(lengths, axis=1, initial=math.inf)

    order = np.argsort(lengths, axis=1, kind="stable")
    result = np.full(len(nodes), math.inf)
    remaining = np.arange(len(nodes))
    first, batch = 0, 1
    while remaining.size and first < order.shape[1]:
        # Try the closest candidate first. Only occluded vertices need more rays.
        candidates = order[remaining, first : first + batch]
        rows = remaining[:, None]
        origins = starts[rows, candidates]
        ends = np.broadcast_to(nodes[rows], origins.shape)
        lines = shapely.linestrings(np.stack([origins, ends], axis=2))
        visible = np.ones(candidates.shape, dtype=bool)
        for interior in interiors:
            visible &= ~shapely.intersects(interior, lines)
        best = np.fmin.reduce(
            np.where(visible, lengths[rows, candidates], math.inf), axis=1, initial=math.inf
        )
        found = np.isfinite(best)
        result[remaining[found]] = best[found]
        remaining = remaining[~found]
        first += batch
        batch = min(batch * 8, _SEED_BATCH_CANDIDATES)
    return result


def _seed_lengths(geom: Any, segs: Any, vertices: Any, interiors: list[Any]) -> Any:
    """Shortest admissible straight segments from the whole shape to each slot vertex.

    The minimum on a visible part of a boundary segment is attained at the
    perpendicular foot, a segment end, or where the sight line grazes an obstacle
    vertex. The last case is represented by the path through that graph vertex
    (#7058). Keep every foot and every distinct endpoint, including hole rings
    and disconnected parts.
    """
    import numpy as np
    import shapely

    nodes = np.asarray(vertices, dtype=float).reshape(-1, 2)
    result = np.full(len(nodes), math.inf)
    on_shape = shapely.distance(geom, shapely.points(nodes)) <= 0.0
    result[on_shape] = 0.0
    remaining = np.flatnonzero(~on_shape)
    if not remaining.size or not len(segs):
        return result

    endpoints = np.unique(segs.reshape(-1, 2), axis=0)
    # Bound the product of slot vertices and boundary segments for a dense pour.
    chunk = max(1, _SEED_BATCH_CANDIDATES // (len(segs) + len(endpoints)))
    for first in range(0, len(remaining), chunk):
        rows = remaining[first : first + chunk]
        points = nodes[rows]
        feet = _feet_on_segments(points, segs)
        corners = np.broadcast_to(endpoints, (len(rows), *endpoints.shape))
        starts = np.concatenate([feet, corners], axis=1)
        result[rows] = _visible_seed_lengths(points, starts, interiors)
    return result


def _best_direct_hop(
    segs_a: Any, segs_b: Any, interiors: list[Any], bound: float = math.inf
) -> float:
    """Shortest admissible straight segment from shape A to shape B (``< bound``).

    Candidates are every vertex of A dropped onto every segment of B (its
    perpendicular foot, clamped to the segment) and vice versa; segment-to-
    segment distance is always attained at such a vertex/foot pair.
    """
    import numpy as np

    best = bound
    for src, dst in ((segs_a, segs_b), (segs_b, segs_a)):
        if src.shape[0] == 0 or dst.shape[0] == 0:
            continue
        verts = np.unique(src.reshape(-1, 2), axis=0)
        chunk = max(1, 200_000 // dst.shape[0])
        for lo in range(0, verts.shape[0], chunk):
            vs = verts[lo : lo + chunk]
            feet = _feet_on_segments(vs, dst)  # (P, S, 2)
            starts = np.broadcast_to(vs[:, None, :], feet.shape).reshape(-1, 2)
            ends = feet.reshape(-1, 2)
            lengths = np.hypot(ends[:, 0] - starts[:, 0], ends[:, 1] - starts[:, 1])
            d = _first_admissible(lengths, starts, ends, interiors, best)
            if d < best:
                best = d
    return best


class _VisibilityGraph(NamedTuple):
    vertices: list[tuple[float, float]]
    interiors: list[Any]
    neighbors: list[list[tuple[int, float]]]


class _CensusCutouts(list[Any]):
    """Fixed cutouts shared by every measurement in one board census."""

    @cached_property
    def visibility(self) -> _VisibilityGraph:
        return _slot_visibility(self)


def _slot_visibility(obstacles: list[Any]) -> _VisibilityGraph:
    """Construct the graph of visible slot vertices, independent of the measured nets."""
    import numpy as np
    import shapely

    obstacles = _flatten_polygons(obstacles)
    interiors = _obstacle_interiors(obstacles)
    verts: list[tuple[float, float]] = []
    for obs in obstacles:
        for x, y in list(obs.exterior.coords)[:-1]:
            verts.append((x, y))

    n = len(verts) + 2  # node 0 = source, node 1 = sink
    adj: list[list[tuple[int, float]]] = [[] for _ in range(n)]

    # Rounded slots can have hundreds of vertices. Reuse the eroded interiors
    # and test a row at a time, retaining the scalar positive-length criterion.
    coords = np.asarray(verts)
    for interior in interiors:
        shapely.prepare(interior)
    for i, start in enumerate(coords[:-1]):
        ends = coords[i + 1 :]
        lines = shapely.linestrings(np.stack([np.broadcast_to(start, ends.shape), ends], axis=1))
        # A covered middle third proves an intersection longer than epsilon
        # without constructing the intersection geometry of a long slot chord.
        step = (ends - start) / 3.0
        middle = shapely.linestrings(np.stack([start + step, ends - step], axis=1))
        long_middle = shapely.length(middle) > _EPS
        visible = np.ones(len(ends), dtype=bool)
        for interior in interiors:
            visible &= ~(long_middle & shapely.covers(interior, middle))
            candidates = np.flatnonzero(visible)
            hits = candidates[shapely.intersects(interior, lines[candidates])]
            visible[hits] = shapely.length(shapely.intersection(lines[hits], interior)) <= _EPS
        for offset in np.flatnonzero(visible):
            j = i + 1 + int(offset)
            distance = math.dist(verts[i], verts[j])
            adj[i + 2].append((j + 2, distance))
            adj[j + 2].append((i + 2, distance))
    return _VisibilityGraph(verts, interiors, adj)


def _shortest_detour(geom_a: Any, geom_b: Any, obstacles: list[Any]) -> float:
    """Shortest visibility-graph path from ``geom_a`` to ``geom_b`` around obstacles.

    Nodes are a super-source (``geom_a``), a super-sink (``geom_b``) and every
    obstacle-polygon exterior vertex.  Source/sink edges use the shortest
    admissible segment from the whole shape -- any point of any part, not one
    fixed nearest-point pair or only its vertices -- so the path may leave and
    enter each shape wherever is shortest.  The direct source -> sink edge
    likewise considers every vertex-to-edge foot of both shapes.  An edge
    between two nodes is admissible when the connecting segment does not pass
    through the interior of any obstacle (segments that merely run along a
    slot boundary are allowed -- that is the surface path hugging the milled
    edge).  Returns ``inf`` when no path is found.
    """
    graph = (
        obstacles.visibility
        if isinstance(obstacles, _CensusCutouts)
        else _slot_visibility(obstacles)
    )
    verts, interiors = graph.vertices, graph.interiors
    # Each measured shape adds its own source/sink edges to the shared slot graph.
    adj = [row.copy() for row in graph.neighbors]
    n = len(adj)
    segs_a = _boundary_segments(geom_a)
    segs_b = _boundary_segments(geom_b)

    def _add(i: int, j: int, w: float) -> None:
        adj[i].append((j, w))
        adj[j].append((i, w))

    source = _seed_lengths(geom_a, segs_a, verts, interiors).tolist()
    sink = _seed_lengths(geom_b, segs_b, verts, interiors).tolist()
    for i, (wa, wb) in enumerate(zip(source, sink, strict=True), start=2):
        if wa != math.inf:
            _add(0, i, wa)
        if wb != math.inf:
            _add(1, i, wb)

    # Detour through the slot vertices first; the direct A -> B hop is the
    # expensive search (it is quadratic when a slot occludes every straight
    # line), so it only has to beat this bound.
    dist = [math.inf] * n
    dist[0] = 0.0
    pq: list[tuple[float, int]] = [(0.0, 0)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        if u == 1:
            break
        for nbr, w in adj[u]:
            nd = d + w
            if nd < dist[nbr]:
                dist[nbr] = nd
                heapq.heappush(pq, (nd, nbr))
    return min(dist[1], _best_direct_hop(segs_a, segs_b, interiors, dist[1]))


def surface_path_length(
    geom_a: Any,
    geom_b: Any,
    obstacles: list[Any] | None = None,
    *,
    dimension_x_mm: float = DEFAULT_DIMENSION_X_MM,
    _bridged: bool = False,
) -> tuple[float, float]:
    """Return ``(clearance, creepage)`` between two shapely geometries.

    ``clearance`` is the straight-line ``geom_a.distance(geom_b)``.
    ``creepage`` equals ``clearance`` when the straight nearest-points segment
    does not cross an interior Edge.Cuts cutout; otherwise it is the shortest
    path routing around the intervening slot polygon(s) (``> clearance``).

    Cutout parts narrower than ``dimension_x_mm`` (IEC 60664-1 dimension X)
    are bridged -- measured straight across -- before the search; pass ``0``
    to disable.  The path may leave/enter each shape at any point, not just
    the straight-line nearest pair (#7058).

    Overlapping / touching geometries (``clearance <= 0``) have no meaningful
    surface detour, so ``creepage == clearance`` there too.
    """
    require_shapely("creepage surface-path geometry")
    from shapely.geometry import LineString
    from shapely.ops import nearest_points

    obstacles = obstacles or []
    if not _bridged:
        obstacles = _bridge_narrow_cutouts(obstacles, dimension_x_mm)
    clearance = geom_a.distance(geom_b)
    if clearance <= 0.0 or not obstacles:
        return clearance, clearance

    pa_pt, pb_pt = nearest_points(geom_a, geom_b)
    straight = LineString([(pa_pt.x, pa_pt.y), (pb_pt.x, pb_pt.y)])
    if not _crosses_any_obstacle(straight, obstacles):
        return clearance, clearance

    creepage = _shortest_detour(geom_a, geom_b, obstacles)
    if creepage == math.inf:
        creepage = clearance  # defensive: no admissible path
    # The detour can never be shorter than the straight clearance.
    return clearance, max(creepage, clearance)


# ---------------------------------------------------------------------------
# Census assembly
# ---------------------------------------------------------------------------


def compute_creepage_census(
    pcb: PCB,
    hv_nets: dict[int, str],
    min_mm: float | None = None,
    net_class: str = "HV",
    board: str = "",
    *,
    order_thickness_mm: float | None = None,
    project_board: Path | None = None,
    required_creepage_mm: float | None = None,
    required_clearance_mm: float | None = None,
    standard: str | None = None,
    standard_edition: str | None = None,
    working_voltage: float | None = None,
    pollution_degree: int | None = None,
    material_group: str | None = None,
    creepage_provenance: dict[str, Any] | None = None,
    clearance_provenance: dict[str, Any] | None = None,
    voltage_map: dict[str, VoltageInterval] | None = None,
    standard_obj: CreepageStandard | None = None,
    edge_voltage: float = 0.0,
    overvoltage_category: str = "II",
    insulation: str = DEFAULT_INSULATION,
    rated_supply_voltage: float | None = None,
    recurring_peak_voltage: float | None = None,
    attach_zones: Sequence[Any] | None = None,
    pair_bounds: Mapping[frozenset[str], tuple[float, str]] | None = None,
    exceptions: Sequence[CreepageException] | None = None,
    selected_pairs: Sequence[tuple[str, str]] | None = None,
    outline_uncertainty: OutlineUncertainty | None = None,
) -> CreepageReport:
    """Build the full HV creepage/clearance census for a board.

    Routed-edge tolerance (#10929)
    ------------------------------
    With ``outline_uncertainty`` every ``kind="edge"`` row is also measured
    against the external Edge.Cuts profile contracted inward by the resolved
    ``inward_displacement_mm`` and carried on the row as
    :attr:`CreepagePair.contracted_perimeter`.  Interior slots and cutouts
    stay at their artwork geometry.  The row's own figures remain the artwork
    measurement, but ``pass`` / ``gate_passed`` require both to clear their
    bounds.  Unclosed or unclassified linework reports ``0.0 mm`` contracted
    spacing and fails rather than guessing an inward normal.  ``None`` (the
    default) leaves the census byte-identical to an artwork-only run.

    Selected-pair diagnostic (#10342)
    ---------------------------------
    When ``selected_pairs`` (``[(net_a, net_b), ...]`` board net names) is
    supplied the census is replaced by a *limited diagnostic*: ``hv_nets`` is
    ignored, only the requested unordered pairs are measured (neither endpoint
    needs to be HV; a reversed duplicate is measured once). Request the board edge
    explicitly with BOARD_EDGE_LABEL. A passing cross-face-only path is reported.  The geometry, the
    distance / voltage-interval / pair-bound / rule / witness calculations are
    the census's own.  A pair that cannot be measured (unknown net, net with no
    copper, no path, or -- with a ``voltage_map`` -- an endpoint absent from the
    map) is listed in :attr:`CreepageReport.unresolved_pairs`, which fails both
    verdicts.  In this mode an unmapped selected net is NEVER defaulted to 0 V.

    ``order_thickness_mm`` is the nominal finished thickness selected for purchase.
    Without an explicit value, ``project_board`` identifies the original PCB whose
    project may declare its order thickness, including when measuring staged copper.
    It resolves conflicting CAD thickness declarations and reports the shortest
    cross-face conductor path even when that path passes.

    For every HV net the census records one row per non-HV conductor (the
    binding, smallest-creepage layer) and one row for the board edge.

    The pass/fail threshold comes from either the operator's ``min_mm``
    (phase 1) or a standard-derived ``required_creepage_mm`` /
    ``required_clearance_mm`` (phase 2, #4332), or both -- in which case the
    stricter creepage bound governs per pair.

    Per-net voltage model (#4371)
    -----------------------------
    When ``voltage_map`` (``{net_name: VoltageInterval}``) **and** ``standard_obj``
    are supplied, the requirement is derived **per pair** from the worst-case
    pairwise voltage difference ``dv = max(|a.hi - b.lo|, |b.hi - a.lo|)`` over
    the two nets' closed intervals (#4411) -- a swinging node's excursion can no
    longer hide behind its dominant static value (unmapped nets default to the
    degenerate ``0 V`` interval; the board edge uses the degenerate
    ``edge_voltage`` interval, default ``0 V`` == earth), instead of one global
    working voltage.  Same-potential pairs (``dv <= _ZERO_DV_EPS``) get a
    required creepage/clearance of ``0.0`` and are a trivial PASS -- this
    short-circuits the standard-table lookup (which starts at 50 V and raises
    for ``V <= 0``).  In map mode the HV-vs-HV pairing skip is relaxed so that
    same-class nets at different potentials (bank-vs-bank, phase-vs-phase) are
    also evaluated.  Voltages are treated as worst-case DC-equivalent magnitudes
    about a common reference; AC phase relationships are NOT modelled, so
    ``|dv|`` is conservative for in-phase nets.  ``overvoltage_category``
    (default ``"II"``) selects the Table F.1 rated impulse voltage for the
    per-pair clearance derivation (issue #7057); ``insulation`` (default
    ``"reinforced"``) selects the basic / supplementary / reinforced rule for
    both the per-pair creepage and clearance (issue #7082).

    Attach zones (#8028)
    --------------------
    When ``attach_zones`` (the router's own
    :func:`~kicad_tools.router.pairwise_clearance.build_attach_zones` output) is
    supplied, a ``board`` conductor pair whose binding gap lies inside a zone
    that terminates both nets on that layer is classified ``attach_zone`` and
    carries a *residual*: the pair re-measured with the zone's copper clipped
    away on every layer it covers.  The CLI waives such a row only when the
    residual passes, so a waived witness never masks a failing one elsewhere on
    the same pair (softstart#88).  ``None`` (default) leaves the census unchanged.

    Scoped per-pad-pair exceptions (#10317)
    --------------------------------------
    When ``exceptions`` (the parsed ``--exceptions`` sidecar,
    :func:`creepage_exceptions_from_dict`) is supplied, every net pair whose
    two nets carry at least one exception is **decomposed** instead of
    collapsed to its binding minimum: each pad pair of every footprint sharing
    both nets gets a ``same_footprint`` measurement (carrying the reviewed
    footprint / pad-pair identity and the metric-scoped waiver), and the
    board-level geometry is measured separately. Distinct limiting paths for
    air clearance and surface creepage retain their own rows and witnesses.  The waiver applies per metric (a creepage exception leaves a
    failing air-clearance check on the same pads active), and a second package
    on the same nets, a different pad pair on the same footprint and a board
    track each keep failing independently.  Selectors that do not resolve
    unambiguously on the board raise :exc:`CreepageExceptionError`; entries
    whose nets are not an audited pair waive nothing and are listed in
    :attr:`CreepageReport.exceptions_unused`.  Without ``exceptions`` the
    census is byte-identical to the pre-#10317 behavior.

    In single-voltage mode (no ``voltage_map``) the derived requirement is
    identical for every pair (it depends only on the standard + voltage + PD +
    material group, not on geometry), so it is stamped onto each row -- byte-for
    -byte unchanged from phase 2.
    """
    require_shapely("creepage census")
    if order_thickness_mm is not None and (
        not math.isfinite(order_thickness_mm) or order_thickness_mm <= 0.0
    ):
        raise BoardThicknessError("Order thickness must be a positive finite value in millimetres.")

    # Per-net voltage mode (#4371) requires BOTH a map and a resolved standard
    # table (the table is the only source of a derived requirement).
    map_mode = voltage_map is not None and standard_obj is not None
    if standard_obj is not None and pollution_degree is not None:
        standard_obj.validate_clearance_overrides(
            int(pollution_degree),
            overvoltage_category,
            insulation,
            rated_supply_rms=rated_supply_voltage,
            peak_voltage=recurring_peak_voltage,
        )

    report = CreepageReport(
        net_class=net_class,
        min_mm=min_mm,
        hv_nets=[hv_nets[num] for num in sorted(hv_nets)],
        board=board,
        standard=standard,
        standard_edition=standard_edition,
        working_voltage=working_voltage,
        pollution_degree=pollution_degree,
        material_group=material_group,
        required_creepage_mm=required_creepage_mm,
        required_clearance_mm=required_clearance_mm,
        creepage_provenance=creepage_provenance or {},
        clearance_provenance=clearance_provenance or {},
        voltage_map=(
            {k: _as_interval(v) for k, v in voltage_map.items()}
            if (map_mode and voltage_map is not None)
            else None
        ),
        edge_voltage=edge_voltage,
        insulation=insulation if standard is not None else None,
        rated_supply_voltage=rated_supply_voltage if standard is not None else None,
        recurring_peak_voltage=recurring_peak_voltage if standard is not None else None,
        outline_uncertainty=outline_uncertainty,
    )

    # Scoped per-pad-pair exceptions (#10317): validate the selectors against
    # the board before any geometry runs (an invalid or ambiguous selector
    # fails the census loudly and can never waive a finding), then map them
    # onto net pairs.  A pair carrying any exception is decomposed below
    # instead of collapsing to its binding minimum.
    exception_waivers: dict[tuple[str, tuple[str, str]], dict[str, str]] = {}
    affected_pairs: set[frozenset[int]] = set()
    applied_keys: set[tuple[str, tuple[str, str]]] = set()
    if exceptions:
        exception_waivers, affected_pairs = _scoped_exception_maps(pcb, exceptions)

    def finish_report() -> CreepageReport:
        if exceptions:
            report.exceptions_unused = [
                f"{ex.footprint} pads {ex.pads[0]}-{ex.pads[1]} ({ex.metric})"
                for ex in exceptions
                if (ex.footprint, ex.pads) not in applied_keys
            ]
        return report

    # Merged per-pair provenance (creepage + clearance citations together).
    pair_provenance: dict[str, Any] = {}
    if creepage_provenance:
        pair_provenance["creepage"] = creepage_provenance
    if clearance_provenance:
        pair_provenance["clearance"] = clearance_provenance

    def _make_pair(
        *,
        req_creep: float | None = required_creepage_mm,
        req_clear: float | None = required_clearance_mm,
        prov: dict[str, Any] | None = None,
        **kw: Any,
    ) -> CreepagePair:
        return CreepagePair(
            min_mm=min_mm,
            required_creepage_mm=req_creep,
            required_clearance_mm=req_clear,
            provenance=pair_provenance if prov is None else prov,
            **kw,
        )

    # --- Per-pair |dV| requirement machinery (map mode only, #4371) ---------
    selected_mode = selected_pairs is not None
    net_key = board_net_key(pcb) if selected_mode else _norm_net_key
    norm_vmap: dict[str, VoltageInterval] = {}
    if map_mode:
        assert voltage_map is not None
        for name, voltage in voltage_map.items():
            voltage_key = net_key(name)
            if selected_mode and name != voltage_key and voltage_key in voltage_map:
                continue  # The map supplies the exact board spelling as well.
            norm_vmap[voltage_key] = _as_interval(voltage)
    _req_cache: dict[
        tuple[float, float | None, float | None],
        tuple[float, float, dict[str, Any], dict[str, Any]],
    ] = {}

    def _voltage(name: str) -> VoltageInterval:
        # Unmapped nets default to the degenerate 0 V interval.
        return norm_vmap.get(net_key(name), VoltageInterval(0.0, 0.0))

    def _required_for_dv(
        dv: float,
    ) -> tuple[float, float, dict[str, Any], dict[str, Any]]:
        """Derive ``(req_creepage, req_clearance, creep_prov, clear_prov)`` at ``dv``.

        Memoised by ``(dv, rated_supply_voltage, recurring_peak_voltage)`` so
        the ~1500-pair census performs at most one table lookup per distinct
        voltage difference.  ``dv <= _ZERO_DV_EPS`` short-circuits to a trivial
        ``0.0`` requirement (no lookup).  An out-of-range ``dv`` propagates
        ``StandardLookupError`` (fail loud).
        """
        key = (round(dv, 6), rated_supply_voltage, recurring_peak_voltage)
        cached = _req_cache.get(key)
        if cached is not None:
            return cached
        if dv <= _ZERO_DV_EPS:
            res: tuple[float, float, dict[str, Any], dict[str, Any]] = (0.0, 0.0, {}, {})
        else:
            assert standard_obj is not None and pollution_degree is not None
            creep, cprov = standard_obj.required_creepage(
                dv, int(pollution_degree), material_group or "IIIa", insulation
            )
            # ``dv`` (RMS) is the fallback for the Table F.1 impulse lookup
            # (issue #7057) unless an explicit rated supply or recurring peak
            # override is given (issue #11439).
            clr, clprov = standard_obj.required_clearance(
                dv,
                int(pollution_degree),
                overvoltage_category,
                insulation,
                rated_supply_rms=rated_supply_voltage,
                peak_voltage=recurring_peak_voltage,
            )
            res = (creep, clr, cprov, clprov)
        _req_cache[key] = res
        return res

    def _pair_requirement(
        name_a: str, name_b: str | None, *, edge: bool = False
    ) -> tuple[float, float, dict[str, Any]]:
        """Per-pair ``(req_creepage, req_clearance, provenance)`` from worst-case ``|dV|``.

        Each net is a closed interval (#4411).  The binding stress is the
        worst-case endpoint combination
        ``dv = max(|a.hi - b.lo|, |b.hi - a.lo|)`` -- a swinging node's excursion
        can no longer hide behind its dominant static value.  For two degenerate
        intervals ``(v, v)``/``(w, w)`` this collapses to ``|v - w|``, so scalar
        maps reproduce the pre-range behaviour byte-for-byte.  The board edge is
        the degenerate interval ``(edge_voltage, edge_voltage)``.
        """
        a = _voltage(name_a)
        b = VoltageInterval(edge_voltage, edge_voltage) if edge else _voltage(name_b or "")
        # Worst-case ΔV over interval endpoints, tracking which endpoints governed.
        dv_hi_lo = abs(a.hi - b.lo)
        dv_lo_hi = abs(b.hi - a.lo)
        if dv_hi_lo >= dv_lo_hi:
            dv, a_ep, b_ep, va, vb = dv_hi_lo, "hi", "lo", a.hi, b.lo
        else:
            dv, a_ep, b_ep, va, vb = dv_lo_hi, "lo", "hi", a.lo, b.hi
        bound_prov: dict[str, Any] | None = None
        if pair_bounds and not edge:
            bound = pair_bounds.get(frozenset((net_key(name_a), net_key(name_b or ""))))
            if bound is not None and bound[0] < dv:
                bound_prov = {
                    "unbounded_delta_v_v": round(dv, 4),
                    "max_dv_v": bound[0],
                    "why": bound[1],
                }
                dv = bound[0]
        req_creep, req_clear, cprov, clprov = _required_for_dv(dv)
        voltage_prov: dict[str, Any] = {
            "net_a_v": va,
            "net_b_v": vb,
            "delta_v_v": round(dv, 4),
            "same_potential": dv <= _ZERO_DV_EPS,
        }
        missing = [
            name
            for name in (name_a, None if edge else name_b)
            if name is not None and net_key(name) not in norm_vmap
        ]
        if missing:
            voltage_prov["defaulted_to_zero_v"] = missing
        # Record the governing endpoints only when a genuine swing was involved,
        # so an all-scalar (degenerate) map serialises byte-identically to the
        # pre-#4411 provenance (the endpoint choice is arbitrary when lo == hi).
        if not (a.is_degenerate and b.is_degenerate):
            voltage_prov["net_a_endpoint"] = a_ep
            voltage_prov["net_b_endpoint"] = b_ep
        if bound_prov is not None:
            voltage_prov["pair_bound"] = bound_prov
        prov: dict[str, Any] = {"voltage": voltage_prov}
        if cprov:
            prov["creepage"] = cprov
        if clprov:
            prov["clearance"] = clprov
        return req_creep, req_clear, prov

    sel_partners: dict[int, list[int]] = {}
    sel_keys: list[tuple[int, int]] = []
    selected_edges: set[int] = set()
    if selected_pairs is not None:
        hv_nets, sel_partners, sel_keys, selected_edges = _resolve_selected_pairs(
            pcb,
            selected_pairs,
            set(norm_vmap) if map_mode else None,
            report,
            net_key,
            (lambda a, b: _pair_requirement(a, b, edge=b is None)) if map_mode else None,
        )
        report.hv_nets = []

    if not hv_nets:
        return finish_report()

    def _partners(hv_num: int, unions: dict[int, Any]) -> list[tuple[int, Any]]:
        """Conductors to pair ``hv_num`` against within one layer/face's ``unions``."""
        if selected_mode:
            return [(o, unions[o]) for o in sel_partners.get(hv_num, ()) if o in unions]
        out: list[tuple[int, Any]] = []
        for other_num, geom in unions.items():
            if other_num == 0 or other_num == hv_num:
                continue
            if other_num in hv_nets:
                if not map_mode:
                    continue
                # Canonical dedup: evaluate each HV-HV pair once.
                if other_num < hv_num:
                    continue
            out.append((other_num, geom))
        return out

    number_to_name = {net.number: net.name for net in pcb.nets.values()}
    # Bridge sub-dimension-X cutouts once per census (#7058).
    x_mm = dimension_x_mm(pollution_degree)
    report.dimension_x_mm = x_mm
    obstacles = _CensusCutouts(_bridge_narrow_cutouts(board_slot_obstacles(pcb), x_mm))

    # Per-layer per-net copper unions.
    from shapely.ops import unary_union as _unary_union

    layer_unions: dict[str, dict[int, Any]] = {}
    # Labelled per-item geometry (#8301): lets a witness name the pad / segment /
    # via / zone each closest point lies on, which the union erases.
    layer_items: dict[str, Labelled] = {}
    for layer in pcb.copper_layers:
        items = _net_labelled_geoms_on_layer(pcb, layer.name)
        layer_items[layer.name] = items
        layer_unions[layer.name] = {
            net: _unary_union([g for g, _ in parts]) for net, parts in items.items() if parts
        }

    # Footprint-membership index (#4403): recovers the pad->footprint identity
    # the per-net union erases, so each binding pair can be classified as a
    # board-fixable approach or a component-internal (same-footprint) gap.
    fp_index = _FootprintPadIndex(pcb)

    # Net-0 copper is a floating conductor (#8548): split per layer into connected
    # islands; the pair loop below allows one HV->island->other hop.
    layer_islands: dict[str, list[tuple[Any, str]]] = {
        name: _floating_islands(li.get(0, [])) for name, li in layer_items.items()
    }
    # Distinct items (a THT net-0 pad appears on every copper layer): dedupe by
    # label + footprint-independent bounds.
    report.netless_items = len(
        {
            (lab, tuple(round(v, 4) for v in g.bounds))
            for li in layer_items.values()
            for g, lab in li.get(0, [])
        }
    )

    # Per-layer copper ITEMS (pads/segments/vias/fills), built lazily for the
    # attach-zone residual's cross terms (#8292).
    _item_cache: dict[str, dict[int, list[Any]]] = {}

    def _item_geoms(layer: str) -> dict[int, list[Any]]:
        if layer not in _item_cache:
            _item_cache[layer] = _net_geoms_on_layer(pcb, layer)
        return _item_cache[layer]

    # --- HV-vs-other-conductor pairs (binding layer = smallest creepage) ---
    # (hv_number, other_number) -> (clearance, creepage, layer)
    #
    # In single-voltage mode HV-vs-HV pairs are skipped (an HV net has no
    # meaningful requirement against another net in its own group).  In per-net
    # voltage mode (#4371) that skip is relaxed so same-class nets at different
    # potentials (bank-vs-bank, phase-vs-phase) ARE evaluated; such pairs are
    # deduplicated to a single canonical direction (smaller net number first).
    best: dict[tuple[int, int], tuple[float, float, str]] = {}
    # Same keys: the (a, b) union geometries of the binding layer, for the witness.
    best_geoms: dict[tuple[int, int], tuple[Any, Any]] = {}
    # Same keys: floating-island label when a net-0 hop binds the row (#8548).
    best_via: dict[tuple[int, int], str] = {}
    for layer_name, unions in layer_unions.items():
        for hv_num in hv_nets:
            hv_geom = unions.get(hv_num)
            if hv_geom is None:
                continue
            for other_num, other_geom in _partners(hv_num, unions):
                clearance, creepage = surface_path_length(
                    hv_geom, other_geom, obstacles, _bridged=True
                )
                # Single-hop floating-island path (#8548): HV -> island -> other.
                eff_clr, eff_creep, via_label = _island_hop(
                    hv_geom,
                    other_geom,
                    layer_islands.get(layer_name, ()),
                    obstacles,
                    clearance,
                    creepage,
                )
                key = (hv_num, other_num)
                prev = best.get(key)
                if prev is None or eff_creep < prev[1]:
                    best[key] = (eff_clr, eff_creep, layer_name)
                    best_geoms[key] = (hv_geom, other_geom)
                    if via_label is not None:
                        best_via[key] = via_label
                    else:
                        best_via.pop(key, None)

    # --- Cross-face surface paths through bores / the outline (#9704) -----
    # A non-plated bore wall, a milled slot wall and the board edge are
    # insulating surfaces joining the two outer faces, so a creepage path may
    # run ``conductor A on face 1 -> rim`` + board thickness + ``rim ->
    # conductor B on face 2``.  Each candidate is folded into the pair's
    # creepage as a minimum, so a result can only get stricter, never looser.
    # The rim-per-face distances are independent minima (the standard's own
    # rim-plus-thickness construction), which understates a path whose two rim
    # points differ -- the conservative direction.
    #
    # key -> (creepage, rim label, face of net A, face of net B, geom A, geom B)
    cross_best: dict[tuple[int, int], tuple[float, str, str, str, Any, Any]] = {}
    scoped_cross: dict[tuple[int, int], list[tuple[float, str, str, str, Any, Any]]] = {}
    thickness_mm, thickness_source, declarations = _board_thickness_mm(pcb, order_thickness_mm)
    order_lookup = project_board if order_thickness_mm is None else None
    _copper = pcb.copper_layers
    _faces = [_copper[0].name, _copper[-1].name] if _copper else []
    thickness_errors: dict[tuple[int, int], str] = {}
    project_error: str | None = None
    thickness_evaluated = False
    if len(_faces) == 2 and _faces[0] != _faces[1]:
        rims = _cross_face_rims(pcb, obstacles)
        unions_by_face = {f: layer_unions.get(f, {}) for f in _faces}
        # Straight-line rim distances per (face, net): a lower bound on the
        # surface legs, so pairs whose bound cannot be beaten skip the exact
        # (slot-aware) search entirely.
        straight: list[dict[tuple[str, int], float]] = []
        for rim, _label, _joint in rims:
            dist: dict[tuple[str, int], float] = {}
            for f in _faces:
                for net_num, geom in unions_by_face[f].items():
                    dist[(f, net_num)] = geom.distance(rim)
            straight.append(dist)
        for hv_num in hv_nets:
            for fa, fb in ((_faces[0], _faces[1]), (_faces[1], _faces[0])):
                ga = unions_by_face[fa].get(hv_num)
                if ga is None:
                    continue
                for other_num, gb in _partners(hv_num, unions_by_face[fb]):
                    # Read the project once, on the first actual opposing-face pair.
                    if order_lookup is not None:
                        try:
                            order_thickness_mm = _project_order_thickness(order_lookup)
                        except BoardThicknessError as exc:
                            if not selected_mode:
                                raise
                            project_error = str(exc)
                        order_lookup = None
                        if order_thickness_mm is not None:
                            thickness_mm, thickness_source = order_thickness_mm, "project.kct"
                    key = (hv_num, other_num)
                    if project_error is not None:
                        thickness_errors[key] = project_error
                        continue
                    prev = best.get(key)
                    scoped = frozenset(key) in affected_pairs
                    if scoped:
                        # A waived package gap cannot bound a board path in either direction.
                        bound = math.inf
                    elif prev is not None:
                        # Existing (same-face) row: a cross-face path binds
                        # only by being strictly shorter.
                        bound = prev[1] - _PASS_TOLERANCE
                    elif order_thickness_mm is not None or selected_mode:
                        # An explicit order -- or an explicitly requested pair
                        # (#10342) -- also reports the shortest passing cross-face path.
                        bound = math.inf
                    else:
                        # The pair shares no copper layer.  It enters the
                        # report only when the cross-face path FAILS the
                        # pair's bound -- a passing one keeps the pre-#9704
                        # silence (and the report contents stable).
                        if map_mode:
                            req_creep, _, _ = _pair_requirement(
                                hv_nets[hv_num],
                                number_to_name.get(other_num, f"net{other_num}"),
                            )
                        else:
                            req_creep = required_creepage_mm or 0.0
                        bound = max(min_mm or 0.0, req_creep) - _PASS_TOLERANCE
                    # The other face ordering may already have stored a
                    # candidate for this pair: only a strictly shorter path
                    # replaces it, so the orderings minimise.
                    earlier = cross_best.get(key)
                    if earlier is not None and not scoped:
                        bound = min(bound, earlier[0])
                    best_cand = math.inf
                    best_label: str | None = None
                    for k, (rim, label, joint) in enumerate(rims):
                        lb = straight[k][(fa, hv_num)] + straight[k][(fb, other_num)]
                        limit = min(bound, best_cand)
                        # Zero is a lower bound on any finished thickness. It can
                        # rule a rim out without guessing an unknown thickness.
                        if lb + (thickness_mm or 0.0) >= limit:
                            continue
                        if joint:
                            surface_legs = _min_sum_via_ring(ga, gb, rim)
                        else:
                            leg_a = surface_path_length(ga, rim, obstacles, _bridged=True)[1]
                            leg_b = surface_path_length(rim, gb, obstacles, _bridged=True)[1]
                            surface_legs = leg_a + leg_b
                        if thickness_mm is None:
                            if surface_legs >= limit:
                                continue
                            error = BoardThicknessError(
                                f"Board header thickness {declarations['general']:g} mm and stackup "
                                f"thickness {declarations['stackup']:g} mm disagree. Supply "
                                "the nominal finished thickness selected for purchase with "
                                "--order-thickness-mm or requirements.manufacturing.order_thickness_mm "
                                "in the board's project.kct.",
                                declarations,
                            )
                            if not selected_mode:
                                raise error
                            thickness_errors[key] = str(error)
                            break
                        thickness_evaluated = True
                        cand = surface_legs + thickness_mm
                        if cand < best_cand:
                            best_cand, best_label = cand, label
                    if best_label is not None and best_cand < bound:
                        candidate = (best_cand, best_label, fa, fb, ga, gb)
                        if scoped:
                            scoped_cross.setdefault(key, []).append(candidate)
                        if earlier is None or best_cand < earlier[0]:
                            cross_best[key] = candidate
    for (a, b), detail in thickness_errors.items():
        best.pop((a, b), None)
        cross_best.pop((a, b), None)
        report.unresolved_pairs.append(
            {"nets": [hv_nets[a], number_to_name[b]], "reason": "board_thickness", "detail": detail}
        )
    if thickness_evaluated:
        report.board_thickness_mm = thickness_mm
        report.board_thickness_source = thickness_source
        report.board_thickness_declarations_mm = declarations or None

    def _opposite_face_clearance(geom_a: Any, geom_b: Any) -> float:
        # A crossing candidate has a resolved face separation. The straight
        # 3-D distance bounds any air path around the outline or through a bore.
        assert thickness_mm is not None
        return math.hypot(geom_a.distance(geom_b), thickness_mm)

    def _attach_zone_row(
        layer: str,
        geom_a: Any,
        geom_b: Any,
        hv_num: int,
        other_num: int,
        net_a_name: str,
        net_b_name: str,
    ) -> dict[str, Any] | None:
        """Residual fields when the binding witness lies in an attach zone, else ``None``."""
        if not attach_zones or not _witness_in_attach_zone(
            geom_a, geom_b, attach_zones, net_a_name, net_b_name, layer
        ):
            return None
        if map_mode:
            _rc = _pair_requirement(net_a_name, net_b_name)[0]
        else:
            _rc = required_creepage_mm or 0.0
        r_clr, r_creep, r_layer, r_wit = _attach_zone_residual(
            layer_unions,
            attach_zones,
            hv_num,
            other_num,
            net_a_name,
            net_b_name,
            obstacles,
            item_geoms=_item_geoms,
            bound_mm=max(min_mm or 0.0, _rc),
            layer_islands=layer_islands,
        )
        return {
            "residual_clearance_mm": r_clr,
            "residual_creepage_mm": r_creep,
            "residual_layer": r_layer,
            "residual_witness_mm": r_wit,
        }

    def _scoped_exception_rows(
        hv_num: int, other_num: int, net_a_name: str, net_b_name: str
    ) -> None:
        """Emit per-pad-pair + board rows for an exception-affected net pair (#10317).

        The normal census collapses a net pair to its binding minimum, which
        erases *which* package -- and which pad pair of it -- produced the
        measurement: a waiver scoped to one reviewed pad pair could then never
        leave a second package on the same nets failing.

        Keep both metric minima within each waiver scope. When different
        measurements bind, emit both rows so their witnesses stay attributable.
        """
        groups: dict[tuple[str, str | None, tuple[str, str] | None], list[CreepagePair]] = {}

        def collect(**fields: Any) -> None:
            if map_mode:
                req_creep, req_clear, prov = _pair_requirement(net_a_name, net_b_name)
                fields.update(req_creep=req_creep, req_clear=req_clear, prov=prov)
            row = _make_pair(net_a=net_a_name, net_b=net_b_name, kind="conductor", **fields)
            key = (row.relationship, row.footprint_ref, row.pad_numbers)
            groups.setdefault(key, []).append(row)

        for layer in layer_unions:
            islands = layer_islands.get(layer, ())
            for ref in fp_index.shared_footprint_refs(layer, hv_num, other_num):
                for num_a, ga in fp_index.footprint_pad_polys(layer, ref, hv_num):
                    for num_b, gb in fp_index.footprint_pad_polys(layer, ref, other_num):
                        pads = (num_a, num_b) if num_a <= num_b else (num_b, num_a)
                        key = (ref, pads)
                        applied_keys.add(key)
                        witness = _witness(
                            ga, gb, [(ga, f"{ref}.{num_a}")], [(gb, f"{ref}.{num_b}")]
                        )
                        clr, crp = surface_path_length(ga, gb, obstacles, _bridged=True)
                        collect(
                            layer=layer,
                            clearance_mm=clr,
                            creepage_mm=crp,
                            relationship="same_footprint",
                            witness=witness,
                            footprint_ref=ref,
                            pad_numbers=pads,
                            exception_waivers=exception_waivers.get(key, {}),
                        )
                        if islands:
                            # Even a hop longer than the waived direct path can fail.
                            clr, crp, via = _island_hop(
                                ga, gb, islands, obstacles, math.inf, math.inf
                            )
                            if via is not None:
                                collect(
                                    layer=layer,
                                    clearance_mm=clr,
                                    creepage_mm=crp,
                                    relationship="board",
                                    witness=witness,
                                    via_floating=via,
                                )

        for approach in _board_approaches_after_same_footprint(
            layer_unions, fp_index, hv_num, other_num, obstacles, layer_items, layer_islands
        ):
            az = (
                None
                if approach.via_floating
                else _attach_zone_row(
                    approach.layer, *approach.geoms, hv_num, other_num, net_a_name, net_b_name
                )
            )
            collect(
                layer=approach.layer,
                clearance_mm=approach.clearance,
                creepage_mm=approach.creepage,
                relationship="attach_zone" if az else "board",
                witness=approach.witness,
                via_floating=approach.via_floating,
                **(az or {}),
            )

        for creep, label, fa, fb, ga, gb in scoped_cross.get((hv_num, other_num), []):
            collect(
                layer=f"{fa}/{fb}",
                clearance_mm=_opposite_face_clearance(ga, gb),
                creepage_mm=creep,
                relationship="board",
                via_bore=label,
                witness=_witness(
                    ga, gb, layer_items[fa].get(hv_num, []), layer_items[fb].get(other_num, [])
                ),
            )

        for candidates in groups.values():
            surface = min(candidates, key=lambda r: (r.creepage_mm, r.clearance_mm))
            air = min(candidates, key=lambda r: (r.clearance_mm, r.creepage_mm))
            report.pairs.append(surface)
            if air is not surface:
                report.pairs.append(air)

    for (hv_num, other_num), (clearance, creepage, layer_name) in best.items():
        net_a_name = hv_nets[hv_num]
        net_b_name = number_to_name.get(other_num, f"net{other_num}")
        # Scoped per-pad-pair exceptions (#10317): the pair is decomposed into
        # per-pad-pair + board rows instead of the collapsed binding row, so a
        # waiver scoped to one reviewed pad pair leaves every other candidate
        # failing independently.
        if affected_pairs and frozenset((hv_num, other_num)) in affected_pairs:
            _scoped_exception_rows(hv_num, other_num, net_a_name, net_b_name)
            continue
        via_floating = best_via.get((hv_num, other_num))
        # Cross-face bore/edge path (#9704): when it is shorter than the
        # same-face binding path it takes over the creepage (never the layer,
        # relationship or same-face witness). Compare both clearance bounds.
        cross = cross_best.get((hv_num, other_num))
        via_bore_label: str | None = None
        if cross is not None and cross[0] < creepage - _PASS_TOLERANCE:
            creepage = cross[0]
            via_bore_label = cross[1]
            clearance = min(clearance, _opposite_face_clearance(cross[4], cross[5]))
        # A row bound by a floating-island hop is board-level by nature (#8548):
        # the direct-gap same_footprint / attach-zone classification would not apply.
        if via_floating is not None:
            relationship = "board"
        else:
            relationship = fp_index.relationship(layer_name, hv_num, other_num, clearance)
        residual: dict[str, Any] = {}
        if relationship == "board" and via_floating is None:
            lu = layer_unions[layer_name]
            az = _attach_zone_row(
                layer_name, lu[hv_num], lu[other_num], hv_num, other_num, net_a_name, net_b_name
            )
            if az is not None:
                relationship = "attach_zone"
                residual = az
        li = layer_items[layer_name]
        main_witness = _witness(
            *best_geoms[(hv_num, other_num)], li.get(hv_num, []), li.get(other_num, [])
        )
        rows: list[tuple[str, float, float, str, dict[str, Any], dict[str, Any] | None]] = [
            (layer_name, clearance, creepage, relationship, residual, main_witness)
        ]
        if relationship == "same_footprint" and via_floating is None:
            # #8232: the minimum is component-internal; surface the smallest
            # board-level approach on the same pair as its own row so a waiver
            # of the same_footprint row cannot hide it.
            board_row = min(
                _board_approaches_after_same_footprint(
                    layer_unions, fp_index, hv_num, other_num, obstacles, layer_items, layer_islands
                ),
                key=lambda row: row.creepage,
                default=None,
            )
            if board_row is not None:
                # #8332: classify the residual row like a primary board minimum.
                row_rel, row_res = "board", {}
                az = _attach_zone_row(
                    board_row[2],
                    board_row[3][0],
                    board_row[3][1],
                    hv_num,
                    other_num,
                    net_a_name,
                    net_b_name,
                )
                if az is not None:
                    row_rel, row_res = "attach_zone", az
                rows.append(
                    (board_row[2], board_row[0], board_row[1], row_rel, row_res, board_row[4])
                )
        for row_layer, row_clr, row_creep, row_rel, row_residual, row_witness in rows:
            if map_mode:
                req_creep, req_clear, prov = _pair_requirement(net_a_name, net_b_name)
                report.pairs.append(
                    _make_pair(
                        req_creep=req_creep,
                        req_clear=req_clear,
                        prov=prov,
                        net_a=net_a_name,
                        net_b=net_b_name,
                        kind="conductor",
                        layer=row_layer,
                        clearance_mm=row_clr,
                        creepage_mm=row_creep,
                        relationship=row_rel,
                        witness=row_witness,
                        via_floating=via_floating if row_layer == layer_name else None,
                        via_bore=via_bore_label if row_layer == layer_name else None,
                        **row_residual,
                    )
                )
            else:
                report.pairs.append(
                    _make_pair(
                        net_a=net_a_name,
                        net_b=net_b_name,
                        kind="conductor",
                        layer=row_layer,
                        clearance_mm=row_clr,
                        creepage_mm=row_creep,
                        relationship=row_rel,
                        witness=row_witness,
                        via_floating=via_floating if row_layer == layer_name else None,
                        via_bore=via_bore_label if row_layer == layer_name else None,
                        **row_residual,
                    )
                )

    # --- Cross-face-only pairs (#9704): nets sharing no copper layer -----
    # These pairs had no row at all before #9704; one appears only when the
    # bore/edge path fails its bound, or when the caller supplied an order
    # thickness and asked for the physical measurement (including a pass).
    for (hv_num, other_num), (creepage, label, fa, fb, ga, gb) in cross_best.items():
        if (hv_num, other_num) in best:
            continue  # already folded into its same-face row above
        net_a_name = hv_nets[hv_num]
        net_b_name = number_to_name.get(other_num, f"net{other_num}")
        xf_req_creep, xf_req_clear, xf_prov = (
            _pair_requirement(net_a_name, net_b_name)
            if map_mode
            else (required_creepage_mm, required_clearance_mm, None)
        )
        witness = _witness(
            ga, gb, layer_items[fa].get(hv_num, []), layer_items[fb].get(other_num, [])
        )
        report.pairs.append(
            _make_pair(
                req_creep=xf_req_creep,
                req_clear=xf_req_clear,
                prov=xf_prov,
                net_a=net_a_name,
                net_b=net_b_name,
                kind="conductor",
                layer=f"{fa}/{fb}",
                clearance_mm=_opposite_face_clearance(ga, gb),
                creepage_mm=creepage,
                relationship="board",
                witness=witness,
                via_bore=label,
            )
        )

    if selected_mode:
        copper_nets = {n for unions in layer_unions.values() for n in unions}
        for a_num, b_num in sel_keys:
            if (
                (a_num, b_num) in thickness_errors
                or (a_num, b_num) in best
                or (a_num, b_num) in cross_best
            ):
                continue
            na, nb = hv_nets[a_num], number_to_name.get(b_num, f"net{b_num}")
            bare = [n for n, num in ((na, a_num), (nb, b_num)) if num not in copper_nets]
            if bare:
                reason = "no_copper"
                detail = f"net(s) {', '.join(bare)} declared but carry no copper on this board"
            else:
                reason = "no_measurable_path"
                detail = (
                    "no copper layer carries both nets and no cross-face "
                    "(bore / slot / outline) path joins them"
                )
            report.unresolved_pairs.append({"nets": [na, nb], "reason": reason, "detail": detail})

    # --- HV-vs-board-edge pairs (copper union across all layers) ---
    edge_nets = selected_edges if selected_mode else hv_nets.keys()
    if edge_nets:
        from shapely.ops import unary_union

        edge_geom = board_edge_geometry(pcb)
        classified_rings = _classified_rings(edge_geom)
        perimeter = _external_perimeter(edge_geom)
        # Routed-edge tolerance (#10929): contract only the external profiles,
        # once per census; intervening slots stay obstacles at artwork geometry,
        # clipped to the contracted body.
        contracted = None
        contracted_rings = None
        contracted_obstacles: list[Any] = []
        if outline_uncertainty is not None:
            contracted_pair = _contracted_perimeter(
                edge_geom, outline_uncertainty.inward_displacement_mm
            )
            if contracted_pair is not None:
                contracted, contracted_rings = contracted_pair
                contracted_obstacles = _obstacles_within(obstacles, contracted)
        for hv_num in edge_nets:
            parts = [unions[hv_num] for unions in layer_unions.values() if hv_num in unions]
            if not parts or edge_geom is None or edge_geom.is_empty:
                if selected_mode:
                    report.unresolved_pairs.append(
                        {
                            "nets": [hv_nets[hv_num], BOARD_EDGE_LABEL],
                            "reason": "no_copper" if not parts else "no_board_edge",
                            "detail": "no measurable copper"
                            if not parts
                            else "no Edge.Cuts geometry",
                        }
                    )
                continue
            hv_all = unary_union(parts)
            clearance, creepage = surface_path_length(hv_all, edge_geom, obstacles, _bridged=True)
            hv_items = [it for li in layer_items.values() for it in li.get(hv_num, [])]
            edge_witness = _witness(hv_all, edge_geom, hv_items, "Edge.Cuts")
            if edge_witness is not None:
                if perimeter is None or classified_rings is None:
                    edge_witness["edge_boundary"] = "unclassified"
                    edge_witness["edge_boundary_note"] = (
                        "Edge.Cuts linework does not close into simple rings"
                    )
                else:
                    from shapely.geometry import Point
                    from shapely.ops import nearest_points

                    edge_point = Point(edge_witness["point_b_mm"])
                    matched = [
                        (role, cid)
                        for role, cid, ring in classified_rings
                        if edge_point.distance(ring) <= _EPS
                    ]
                    # A shared vertex belongs to several rings; its label cannot
                    # identify which physical boundary governs this witness.
                    if len(matched) == 1:
                        edge_witness["edge_boundary"], edge_witness["edge_contour_id"] = matched[0]
                        edge_witness["external_perimeter_clearance_mm"] = hv_all.distance(perimeter)
                        pa, pb = nearest_points(hv_all, perimeter)
                        edge_witness["external_perimeter_point_a_mm"] = [pa.x, pa.y]
                        edge_witness["external_perimeter_point_b_mm"] = [pb.x, pb.y]
                    else:
                        edge_witness["edge_boundary"] = "unclassified"
                        roles = {role for role, _cid in matched}
                        edge_witness["edge_boundary_note"] = (
                            "witness point is shared by an external perimeter "
                            "and an interior contour"
                            if len(roles) == 2
                            else "witness point is shared by several contours"
                            if matched
                            else "witness point could not be matched to a single contour"
                        )
            if map_mode:
                req_creep, req_clear, prov = _pair_requirement(hv_nets[hv_num], None, edge=True)
                pair = _make_pair(
                    req_creep=req_creep,
                    req_clear=req_clear,
                    prov=prov,
                    net_a=hv_nets[hv_num],
                    net_b=BOARD_EDGE_LABEL,
                    kind="edge",
                    layer="*",
                    clearance_mm=clearance,
                    creepage_mm=creepage,
                    witness=edge_witness,
                )
            else:
                pair = _make_pair(
                    net_a=hv_nets[hv_num],
                    net_b=BOARD_EDGE_LABEL,
                    kind="edge",
                    layer="*",
                    clearance_mm=clearance,
                    creepage_mm=creepage,
                    witness=edge_witness,
                )
            if outline_uncertainty is not None:
                pair.contracted_perimeter = _contracted_edge_measurement(
                    hv_all,
                    hv_items,
                    contracted,
                    contracted_obstacles,
                    contracted_rings,
                    req_creepage=pair.governing_creepage_mm,
                    req_clearance=pair.required_clearance_mm,
                )
            report.pairs.append(pair)

    if selected_mode:
        for row in report.pairs:
            row.governing_voltage_v = (
                row.provenance.get("voltage", {}).get("delta_v_v") if map_mode else working_voltage
            )

    # An inner-layer minimum can hide an actionable outer approach. Keep the
    # geometric diagnostics independent of surface-path, air and waiver verdicts.
    _add_outer_face_witnesses(report.pairs, number_to_name, layer_unions, layer_items)

    # Deterministic ordering: by net A, then edge last, then net B; within a
    # net pair the collapsed/#8232 rows keep their historical order
    # (same-footprint before board), and the #10317 per-pad-pair rows sort by
    # (footprint reference, pad numbers).
    report.pairs.sort(
        key=lambda p: (
            p.net_a,
            p.kind == "edge",
            p.net_b,
            p.relationship != "same_footprint",
            p.footprint_ref or "",
            p.pad_numbers or ("", ""),
        )
    )
    return finish_report()


NO_COMMON_PAIR = "no common pair"
OUTER_FACE_GAPS_BASIS = (
    "net-wide geometric, direct same-face copper distances; not a surface path "
    "around a slot, not a through-air path around a sidewall, and not a "
    "solid-insulation qualification"
)


def _add_outer_face_witnesses(
    pairs: list[CreepagePair],
    number_to_name: dict[int, str],
    layer_unions: dict[str, dict[int, Any]],
    layer_items: dict[str, Labelled],
) -> None:
    by_name = {name: number for number, name in number_to_name.items()}
    faces = ("F.Cu", "B.Cu")
    inner_layers = layer_unions.keys() - set(faces)
    cache: dict[tuple[int, int], dict[str, dict[str, Any]]] = {}
    for pair in pairs:
        if pair.kind != "conductor" or pair.layer not in inner_layers:
            continue
        num_a, num_b = by_name.get(pair.net_a), by_name.get(pair.net_b)
        if num_a is None or num_b is None:
            # Undeclared net number: no net-wide union to measure (same
            # degradation as the census's other net-name lookups).
            continue
        key = (num_a, num_b)
        if key not in cache:
            gaps: dict[str, dict[str, Any]] = {}
            for face in faces:
                unions = layer_unions.get(face, {})
                a, b = key
                witness = None
                if a in unions and b in unions:
                    items = layer_items[face]
                    witness = _witness(unions[a], unions[b], items[a], items[b])
                if witness is None:
                    # AC2 (#10984): never omit a face silently.
                    gaps[face] = {"status": NO_COMMON_PAIR}
                else:
                    gaps[face] = {
                        "direct_gap_mm": round(unions[a].distance(unions[b]), 4),
                        "point_a_mm": [round(v, 4) for v in witness["point_a_mm"]],
                        "point_b_mm": [round(v, 4) for v in witness["point_b_mm"]],
                        "item_a": witness["item_a"],
                        "item_b": witness["item_b"],
                    }
            cache[key] = gaps
        pair.outer_face_copper_gaps = cache[key]


def _resolve_selected_pairs(
    pcb: PCB,
    selected_pairs: Sequence[tuple[str, str]],
    mapped_keys: set[str] | None,
    report: CreepageReport,
    net_key: Callable[[str], str],
    requirement: Callable[[str, str | None], tuple[float, float, dict[str, Any]]] | None,
) -> tuple[dict[int, str], dict[int, list[int]], list[tuple[int, int]], set[int]]:
    """Resolve requested net-name pairs to board net numbers (#10342).

    Records the de-duplicated request on ``report.selected_pairs`` and every pair
    that cannot be measured on ``report.unresolved_pairs`` (``unknown_net``,
    ``identical_nets``, ``no_potential``).  ``mapped_keys`` is the board-resolved
    voltage-map key set, or ``None`` when no per-net potentials are in play.
    Returns first endpoint nets, partners, ordered copper pairs and edge-selection net numbers;
    each unordered pair appears once, oriented as first requested.
    """
    by_name = {net.name: net.number for net in pcb.nets.values() if net.number and net.name}
    number_to_name = {num: name for name, num in by_name.items()}

    # KiCad net numbers are nonnegative. This token is local to resolving requests.
    edge_token = -1
    number_to_name[edge_token] = BOARD_EDGE_LABEL
    edge_nets: set[int] = set()

    def resolve(name: str) -> int | None:
        return edge_token if name == BOARD_EDGE_LABEL else by_name.get(net_key(name))

    first_nets: dict[int, str] = {}
    partners: dict[int, list[int]] = {}
    ordered: list[tuple[int, int]] = []
    seen: set[frozenset[Any]] = set()
    report.selected_pairs = []
    for raw_a, raw_b in selected_pairs:
        a_num, b_num = resolve(raw_a), resolve(raw_b)
        ident = frozenset(
            (a_num if a_num is not None else ("?", _norm_net_key(raw_a)),)
            + (b_num if b_num is not None else ("?", _norm_net_key(raw_b)),)
        )
        if ident in seen:
            continue  # reversed or repeated request: measured once
        seen.add(ident)
        report.selected_pairs.append((raw_a, raw_b))
        unknown = [raw for raw, num in ((raw_a, a_num), (raw_b, b_num)) if num is None]
        if unknown:
            report.unresolved_pairs.append(
                {
                    "nets": [raw_a, raw_b],
                    "reason": "unknown_net",
                    "detail": f"net(s) {', '.join(unknown)} not found on the board",
                }
            )
            continue
        assert a_num is not None and b_num is not None
        if a_num == b_num:
            report.unresolved_pairs.append(
                {
                    "nets": [raw_a, raw_b],
                    "reason": "identical_nets",
                    "detail": "both names resolve to the same net",
                }
            )
            continue
        if a_num == edge_token:
            a_num, b_num = b_num, a_num
        if mapped_keys is not None:
            absent = [
                number_to_name[n]
                for n in (a_num, b_num)
                if n != edge_token and number_to_name[n] not in mapped_keys
            ]
            if absent:
                report.unresolved_pairs.append(
                    {
                        "nets": [number_to_name[a_num], number_to_name[b_num]],
                        "reason": "no_potential",
                        "detail": (
                            f"net(s) {', '.join(absent)} absent from the voltage map; "
                            "an unmapped selected net is not assumed to be 0 V"
                        ),
                    }
                )
                continue
        if requirement is not None:
            try:
                requirement(
                    number_to_name[a_num], None if b_num == edge_token else number_to_name[b_num]
                )
            except StandardLookupError as exc:
                report.unresolved_pairs.append(
                    {"nets": [raw_a, raw_b], "reason": "standard_lookup", "detail": str(exc)}
                )
                continue
        first_nets[a_num] = number_to_name[a_num]
        if b_num == edge_token:
            edge_nets.add(a_num)
            continue
        partners.setdefault(a_num, []).append(b_num)
        ordered.append((a_num, b_num))
    return first_nets, partners, ordered, edge_nets


def apply_census_waivers(report: CreepageReport, *, waive_same_footprint: bool = False) -> None:
    """Mark waived pairs on ``report`` (shared by ``kct creepage`` and readiness).

    Same-footprint waiver (#4403): component-internal pairs are marked waived
    only when ``waive_same_footprint`` is set.  Attach-zone waiver (#8028): rows
    the census classified ``attach_zone`` (which only happens when the census
    was given ``attach_zones``) are waived when the copper outside the zone
    still passes; a failing residual keeps the pair FAIL.  Waived pairs stay
    listed; only :attr:`CreepageReport.gate_passed` honours them, never
    :attr:`CreepageReport.passed`.
    """
    if waive_same_footprint:
        for pair in report.pairs:
            if pair.relationship == "same_footprint":
                pair.waived = True
    for pair in report.pairs:
        if pair.relationship == "attach_zone" and pair.residual_passed:
            pair.waived = True
