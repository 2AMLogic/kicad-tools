#!/usr/bin/env python3
"""
Charlieplex LED Grid - Complete Design Generation

This script demonstrates the complete PCB design workflow:
1. Create project file
2. Create schematic with MCU, resistors, and LED matrix
3. Run ERC validation
4. Generate PCB with component placement
5. Route PCB traces
6. Run DRC validation

The design is a 3x3 charlieplexed LED grid driven by 4 GPIO pins,
demonstrating how N pins can drive N*(N-1) LEDs.

Usage:
    python generate_design.py [output_dir]

If no output directory is specified, files are written to ./output/
"""

import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

from design_spec import (
    LED_CONNECTIONS,
)

from kicad_tools.core.project_clearance import netclass_assignment_value
from kicad_tools.core.project_file import (
    add_netclass_definition,
    add_netclass_patterns,
    create_minimal_project,
    get_net_settings,
    save_project,
)
from kicad_tools.dev import warn_if_stale
from kicad_tools.lvs import write_lvs_report
from kicad_tools.operations.pintype import annotate_pcb_file_pintypes
from kicad_tools.recipes.gate import evaluate_pipeline_gate
from kicad_tools.recipes.precondition import require_spec

# Warn if running source scripts with stale pipx install
warn_if_stale()

# Staging directory for a not-yet-gated manufacturing export (#9800).
CANDIDATE_DIRNAME = "manufacturing-candidate"

#: The classes the reviewed board routes at (Issue #10663): 0.20 mm signal
#: copper and 0.50 mm power copper, as the reviewed PCB and the authored
#: ``output/net_class_map.json`` agree.  class -> (track width, the router's
#: own clearance, the nets it covers).
SIGNAL_TRACK_WIDTH_MM = 0.2
POWER_TRACK_WIDTH_MM = 0.5
REVIEWED_NETCLASSES = {
    "Audio": (SIGNAL_TRACK_WIDTH_MM, 0.15, ("LINE_A", "LINE_B", "LINE_C", "LINE_D")),
    "Clock": (SIGNAL_TRACK_WIDTH_MM, 0.2, ("ISP_SCK",)),
    "Debug": (SIGNAL_TRACK_WIDTH_MM, 0.15, ("RESET",)),
    "Digital": (SIGNAL_TRACK_WIDTH_MM, 0.15, ("NODE_A", "NODE_B", "NODE_C", "NODE_D")),
    "Power": (POWER_TRACK_WIDTH_MM, 0.2, ("GND", "VCC")),
}
#: Copper-edge gap ``tht_smd_spacing`` warns below (the observed JLC band,
#: Issue #9421); a fiducial seated closer to a through-hole pad ships as a
#: reviewed warning, so the recipe seats its fiducials outside it (#11381).
FIDUCIAL_THT_SPACING_MM = 3.05


# =============================================================================
# Schematic Generation
# =============================================================================


def create_charlieplex_schematic(output_dir: Path) -> Path:
    from hardware_design import write_schematic

    return write_schematic(output_dir / "charlieplex_3x3.kicad_sch")


def create_charlieplex_pcb(output_dir: Path) -> Path:
    from hardware_design import write_pcb

    return write_pcb(output_dir / "charlieplex_3x3.kicad_pcb")


# =============================================================================
# Project, ERC, Routing, DRC
# =============================================================================


def author_reviewed_netclasses(project_data: dict) -> dict:
    """Declare the five net classes the reviewed board routes at.

    While the recipe left these classes to ``kct route``, each reached the
    routed project as a clone of ``Default`` -- whose ``track_width`` is the
    fabrication floor, 0.127 mm -- and the publisher's cleanup, which honours
    project class widths (Issue #10189), narrowed all 144 reviewed segments to
    it (Issue #10663).  A router-declared class never replaces an authored
    one, so the recipe states the classes it reviewed: their track widths, the
    router's own clearances, and the nets each covers, both as
    schematic-visible literal patterns and as the PCB assignment cache.

    Args:
        project_data: Project data from ``create_minimal_project``.

    Returns:
        The same ``project_data`` dict.
    """
    settings = get_net_settings(project_data)
    assignments: dict[str, object] = {}
    for name, (width, clearance, nets) in REVIEWED_NETCLASSES.items():
        add_netclass_definition(project_data, name, track_width=width, clearance=clearance)
        add_netclass_patterns(project_data, name, list(nets))
        assignments.update({net: netclass_assignment_value(settings, name) for net in nets})
    settings["netclass_assignments"] = dict(sorted(assignments.items()))
    return project_data


def create_project(output_dir: Path, project_name: str) -> Path:
    """Create a KiCad project file."""
    print("\n" + "=" * 60)
    print("Creating Project File...")
    print("=" * 60)

    output_dir.mkdir(parents=True, exist_ok=True)

    filename = f"{project_name}.kicad_pro"
    project_data = author_reviewed_netclasses(create_minimal_project(filename))

    project_path = output_dir / filename
    save_project(project_data, project_path)
    print(f"\n   Project: {project_path}")

    return project_path


def run_erc(sch_path: Path) -> bool:
    """Run ERC on the schematic."""
    from kicad_tools.cli.runner import find_kicad_cli
    from kicad_tools.cli.runner import run_erc as kicad_run_erc
    from kicad_tools.erc import ERCReport

    print("\n" + "=" * 60)
    print("Running ERC...")
    print("=" * 60)

    kicad_cli = find_kicad_cli()
    if not kicad_cli:
        print("\n   WARNING: kicad-cli not found - skipping ERC")
        return True

    result = kicad_run_erc(sch_path)

    if not result.success:
        print(f"\n   Error running ERC: {result.stderr}")
        return False

    try:
        report = ERCReport.load(result.output_path)
    except Exception as e:
        print(f"\n   Error parsing ERC report: {e}")
        return False
    finally:
        if result.output_path:
            result.output_path.unlink(missing_ok=True)

    violations = [v for v in report.violations if not v.excluded]
    error_count = sum(1 for v in violations if v.is_error)

    if error_count > 0:
        print(f"\n   Found {error_count} ERC errors:")
        for v in [v for v in violations if v.is_error][:5]:
            print(f"      - [{v.type_str}] {v.description}")
        return False
    else:
        print("\n   No ERC errors found!")
        return True


# Declared supply currents from project.kct (A), mapped onto nets (Issue #7206).
AMPACITY_TARGETS_A = {"VCC": 0.1}


def _copper_signature(path: Path) -> tuple:
    """Uuid-insensitive geometry signature of a board's segments and vias."""
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.load(str(path))
    segments = sorted(
        (
            seg.layer,
            seg.net_number,
            round(seg.start[0], 6),
            round(seg.start[1], 6),
            round(seg.end[0], 6),
            round(seg.end[1], 6),
            seg.width,
        )
        for seg in pcb.segments
    )
    vias = sorted(
        (
            via.net_number,
            round(via.position[0], 6),
            round(via.position[1], 6),
            via.size,
        )
        for via in pcb.vias
    )
    return (segments, vias)


def _graft_copper(base: Path, donor: Path) -> bool:
    """Copy *donor*'s copper (segments and vias) into *base* when it differs.

    ``kct optimize-traces`` re-mints unrelated uuids every run, so its saved
    file is not byte-stable even when the copper is.  The recipe therefore
    grafts only the donor's copper into its own file -- and skips the graft
    entirely once the copper is geometry-identical, so the fixed point keeps
    its own stable uuids (#9467).
    """
    from copy import deepcopy

    from kicad_tools.sexp import parse_file, serialize_sexp

    if _copper_signature(base) == _copper_signature(donor):
        return False
    base_doc = parse_file(base)
    donor_doc = parse_file(donor)
    for tag in ("segment", "via"):
        for node in [child for child in base_doc.children if child.name == tag]:
            base_doc.remove(node)
    for tag in ("segment", "via"):
        for node in [child for child in donor_doc.children if child.name == tag]:
            base_doc.append(deepcopy(node))
    base.write_text(serialize_sexp(base_doc))
    return True


def _canonicalize_copper(routed_path: Path) -> None:
    """Rewrite track uuids and ordering deterministically (Issue #9467).

    The cleanup chain's rewrites serialize segments in hash-seed-dependent
    iteration order, so two regenerations of the same route would differ
    byte-wise.  Sorting segments by geometry and deriving each uuid from that
    key makes the cleanup's fixed point byte-identical across runs.
    """
    import uuid as uuidlib

    from kicad_tools.sexp import SExp, parse_file, serialize_sexp

    doc = parse_file(routed_path)
    segment_indices = [i for i, child in enumerate(doc.children) if child.name == "segment"]
    if not segment_indices:
        return

    net_numbers: dict[str, int] = {}
    for child in doc.children:
        if child.name == "net":
            num = child.get_int(0)
            name = child.get_string(1)
            if num is not None and name is not None:
                net_numbers[name] = num

    def key(node: SExp) -> tuple[str, int, float, float, float, float, float]:
        layer_node = node.find_child("layer")
        if layer_node is not None:
            layer = layer_node.get_string(0) or ""
        elif (layers_node := node.find_child("layers")) is not None:
            layer = next(
                (
                    name
                    for i in range(len(layers_node.values))
                    if (name := layers_node.get_string(i)) and name.endswith(".Cu")
                ),
                "",
            )
        else:
            layer = ""
        net_node = node.find_child("net")
        net_num = net_node.get_int(0) if net_node is not None else None
        if net_num is None and net_node is not None:
            net_num = net_numbers.get(net_node.get_string(0) or "", 0)
        start_node = node.find_child("start")
        start_x = (start_node.get_float(0) if start_node is not None else None) or 0.0
        start_y = (start_node.get_float(1) if start_node is not None else None) or 0.0
        end_node = node.find_child("end")
        end_x = (end_node.get_float(0) if end_node is not None else None) or 0.0
        end_y = (end_node.get_float(1) if end_node is not None else None) or 0.0
        width_node = node.find_child("width")
        width = (width_node.get_float(0) if width_node is not None else None) or 0.0
        return (
            layer,
            net_num or 0,
            round(start_x, 6),
            round(start_y, 6),
            round(end_x, 6),
            round(end_y, 6),
            width,
        )

    ordered = sorted((doc.children[i] for i in segment_indices), key=key)
    for idx, seg_node in zip(segment_indices, ordered, strict=True):
        doc.children[idx] = seg_node
    for index, seg_node in enumerate(ordered):
        canonical_uuid = str(
            uuidlib.uuid5(uuidlib.NAMESPACE_OID, f"board02-copper:{index}:{key(seg_node)}")
        )
        uuid_node = seg_node.find_child("uuid")
        if uuid_node is None:
            uuid_node = seg_node.find_child("tstamp")
        if uuid_node is not None and uuid_node.get_atoms():
            uuid_node.set_atom(0, canonical_uuid)
        elif uuid_node is not None:
            uuid_node.append(SExp.quoted_atom(canonical_uuid))
        else:
            seg_node.append(SExp.list("uuid", SExp.quoted_atom(canonical_uuid)))
    routed_path.write_text(serialize_sexp(doc))


def _restamp_uuids(routed_path: Path) -> None:
    """Derive every uuid from its subtree's uuid-stripped serialization.

    ``kicad-cli pcb drc --refill-zones --save-board`` mints fresh random
    uuids for any node that lacks one (footprint properties, graphics
    points, ...).  Re-deriving each uuid from the serialized shape of the
    subtree it belongs to (uuid values stripped, so the stamp is idempotent)
    makes the refill's output byte-stable across runs; pcbnew preserves
    existing uuids, so the release's own refill rewrites nothing (#9467).
    """
    import uuid as uuidlib

    from kicad_tools.sexp import parse_file, serialize_sexp

    doc = parse_file(routed_path)

    def strip_uuids(node):
        return "".join(line for line in serialize_sexp(node).splitlines() if "(uuid " not in line)

    seen: dict[str, int] = {}

    def walk(node, ref):
        if node.name == "footprint":
            for child in node.children:
                if (
                    child.name == "property"
                    and child.get_first_atom() == "Reference"
                    and len(child.children) > 1
                ):
                    ref = f"{ref}/{child.children[1].get_first_atom()}"
        for child in node.children:
            walk(child, ref)
        uuid_node = node.find_child("uuid")
        if uuid_node is not None:
            key = f"board02:{ref}:{strip_uuids(node)}"
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                key = f"{key}#{seen[key]}"
            uuid_node.set_atom(0, str(uuidlib.uuid5(uuidlib.NAMESPACE_OID, key)))

    walk(doc, "board")
    routed_path.write_text(serialize_sexp(doc))


def stabilize_release_copper(routed_path: Path) -> None:
    """Step 5.5 (#9467): ship the release cleanup chain's fixed point.

    ``kct readiness --generate`` re-runs ``dedupe -> prune -> optimize-traces
    --drc-aware`` and ``kicad-cli pcb drc --refill-zones --save-board`` on
    the shipped board (the refill re-serializes the file and stamps uuids on
    uuid-less nodes, so the shipped board must already be in that form or
    the package's renders gate sees it as changed).  The recipe first
    iterates the python-side cleanup chain to a byte-stable fixed point,
    then normalizes through one refill, re-derives the uuids the refill
    minted, and refills once more -- packaging's own run then rewrites
    nothing and the committed renders stay valid.  The optimizer runs on a
    scratch copy and only its copper is grafted back, because its serializer
    re-mints unrelated uuids each run.
    """
    import hashlib
    import os
    import shutil
    import tempfile

    from kicad_tools.cli.runner import run_refill_zones
    from kicad_tools.pcb_prune import cleanup_copper

    env = {**os.environ, "PYTHONHASHSEED": "42"}
    for _ in range(4):
        before = hashlib.sha256(routed_path.read_bytes()).hexdigest()
        print(f"   Copper cleanup: {cleanup_copper(routed_path)}")
        with tempfile.TemporaryDirectory(prefix="board02-optimize-") as scratch:
            donor = Path(scratch) / routed_path.name
            shutil.copy2(routed_path, donor)
            for suffix in (".kicad_pro", ".kicad_dru"):
                sidecar = routed_path.with_suffix(suffix)
                if sidecar.exists():
                    shutil.copy2(sidecar, donor.with_suffix(suffix))
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "kicad_tools.cli",
                    "optimize-traces",
                    str(donor),
                    "--drc-aware",
                    "--mfr",
                    "jlcpcb",
                    "--project",
                    str(donor.with_suffix(".kicad_pro")),
                    "--format",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=300,
                env=env,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"optimize-traces failed ({result.returncode}): {result.stdout}{result.stderr}"
                )
            _graft_copper(routed_path, donor)
        _canonicalize_copper(routed_path)
        after = hashlib.sha256(routed_path.read_bytes()).hexdigest()
        if after == before:
            break
    else:
        raise RuntimeError("Board02 release copper cleanup did not reach a fixed point in 4 passes")
    # Phase 2: adopt the optimizer's own serialization (footprint order and
    # uuid stamps the release's in-run pass will reproduce), then make its
    # uuids deterministic and normalize through one refill.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "kicad_tools.cli",
            "optimize-traces",
            str(routed_path),
            "--drc-aware",
            "--mfr",
            "jlcpcb",
            "--project",
            str(routed_path.with_suffix(".kicad_pro")),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"optimize-traces failed ({result.returncode}): {result.stdout}{result.stderr}"
        )
    _restamp_uuids(routed_path)
    refill = run_refill_zones(routed_path)
    if not refill.success:
        raise RuntimeError(f"zone refill failed: {refill.stderr}")


#: What ``kct route`` leaves beside the routed board (#8156 stem-keyed
#: sidecars, the #5639 access witness, the routing plan and decisions log).
#: Board 02 commits the authored ``net_class_map.json``/``fab_profile.json``
#: only: a stem-keyed net-class map would shadow the authored one for every
#: reader (``resolve_committed_net_class_map``), dropping its
#: ``preferred_layers`` and ampacity declarations, and the routing plan
#: records an absolute host path (#6532).
ROUTER_SIDECAR_SUFFIXES = (
    ".net_class_map.json",
    ".fab_profile.json",
    ".routing_plan.json",
    ".decisions.json",
    ".access_witness.json",
    ".route.json",
)


def drop_router_sidecars(routed_path: Path) -> None:
    """Remove ``kct route``'s byproduct sidecars next to ``routed_path`` (#9467)."""
    for suffix in ROUTER_SIDECAR_SUFFIXES:
        routed_path.with_name(routed_path.stem + suffix).unlink(missing_ok=True)


def clear_fiducial_tht_spacing(
    routed_path: Path,
) -> list[tuple[str, tuple[float, float], tuple[float, float]]]:
    """Step 5.6 (Issue #11381): seat every fiducial clear of through-hole pads.

    ``kct pcb add-fiducials`` sites are copper-free, but its search never
    looks at ``tht_smd_spacing``: on this board the bottom-right site sat
    2.65 mm from J2.5, inside the rule's observed JLC band, and shipped as a
    reviewed warning. A fiducial inside the band moves to the nearest site
    that is free by the placer's own model (its copper keepout, edge margin
    and 0.5 mm grid) and keeps its copper at least ``FIDUCIAL_THT_SPACING_MM``
    from every through-hole pad. Nothing else on the board moves, and the
    board-ID silkscreen placed afterwards sees the fiducial at its new site.
    Returns ``(reference, old site, new site)`` for each fiducial moved.
    """
    from shapely.affinity import translate
    from shapely.geometry import Point, Polygon
    from shapely.strtree import STRtree

    from kicad_tools.cli.pcb_add_fiducials import (
        _GRID_STEP_MM,
        _MIN_SPACING_MM,
        DEFAULT_EDGE_MARGIN_MM,
        DEFAULT_KEEPOUT_MM,
        _build_obstacles,
        _collinear,
        _is_fiducial,
    )
    from kicad_tools.geometry.copper import pad_copper_outline
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.rules.tht_smd_spacing import WARNING_MM, check_tht_smd_spacing

    if WARNING_MM != FIDUCIAL_THT_SPACING_MM:
        raise RuntimeError("Board02 fiducial seating band drifted from tht_smd_spacing; re-review")
    pcb = PCB.load(routed_path)
    board = Polygon(pcb.get_board_outline()).buffer(0)
    inner = board.buffer(-DEFAULT_EDGE_MARGIN_MM)
    x0, y0, x1, y1 = board.bounds
    fiducials = [fp for fp in pcb.footprints if _is_fiducial(fp)]
    # Pad outlines are built in the footprint frame, so a fiducial's own copper
    # translates with its origin and the THT copper stays absolute.
    tht_copper = [
        pad_copper_outline(pad, fp.position, fp.rotation)
        for fp in pcb.footprints
        for pad in fp.pads
        if pad.type == "thru_hole"
    ]
    moves = []
    for fp in fiducials:
        copper = [pad_copper_outline(pad, fp.position, fp.rotation) for pad in fp.pads]
        if all(s.distance(tht) >= FIDUCIAL_THT_SPACING_MM for s in copper for tht in tht_copper):
            continue
        side = "front" if fp.layer == "F.Cu" else "back"
        seated = Point(fp.position).buffer(0.5)  # how the placer registers an existing fiducial
        obstacles = [
            g for g in _build_obstacles(pcb, side, DEFAULT_KEEPOUT_MM) if not g.equals(seated)
        ]
        tree = STRtree(obstacles)
        others = [other.position for other in fiducials if other is not fp]
        relative = [translate(s, -fp.position[0], -fp.position[1]) for s in copper]
        sites = []
        for i in range(int((x1 - x0) / _GRID_STEP_MM) + 2):
            for j in range(int((y1 - y0) / _GRID_STEP_MM) + 2):
                x, y = x0 + i * _GRID_STEP_MM, y0 + j * _GRID_STEP_MM
                disc = Point(x, y).buffer(DEFAULT_KEEPOUT_MM)
                if not inner.contains(Point(x, y)) or any(
                    disc.intersects(obstacles[k]) for k in tree.query(disc)
                ):
                    continue
                moved = [translate(s, x, y) for s in relative]
                if any(
                    s.distance(tht) < FIDUCIAL_THT_SPACING_MM for s in moved for tht in tht_copper
                ):
                    continue
                if any(math.hypot(x - ox, y - oy) < _MIN_SPACING_MM for ox, oy in others):
                    continue
                sites.append((x, y))
        if not sites:
            raise RuntimeError(f"Board02 fiducial {fp.reference} has no site clear of THT pads")
        old = fp.position
        site = min(sites, key=lambda p: (math.hypot(p[0] - old[0], p[1] - old[1]), p))
        if _collinear([*others, site]):
            raise RuntimeError(f"Board02 fiducial {fp.reference} would make the sites collinear")
        print(f"   Fiducial {fp.reference} seated clear of THT pads: {old} -> {site}")
        fp.position = site
        moves.append((fp.reference, old, site))
    if not moves:
        return moves
    pcb.save(routed_path)
    refs = {ref for ref, _old, _new in moves}
    left = [
        v.message
        for v in check_tht_smd_spacing(PCB.load(routed_path)).violations
        if v.rule_id == "tht_smd_spacing" and any(item.split(".")[0] in refs for item in v.items)
    ]
    if left:
        raise RuntimeError(f"Board02 fiducial still inside the tht_smd_spacing band: {left}")
    return moves


def declare_ampacity_targets(output_dir: Path) -> None:
    """Declare the spec's supply currents as ``target_ampacity`` (Issue #7206).

    project.kct declares these currents; kct never infers which net carries
    them, so the net-class-map sidecar must map them or ``kct check`` reports
    ``ampacity: unknown``.
    """
    import json

    # Issue #7539: runs right after route_pcb, before anything else is
    # guaranteed to have created output_dir (a stubbed or partial route never
    # writes the routed PCB), so create it rather than masking the
    # route_success fast-fail gate's message with an ENOENT.
    output_dir.mkdir(parents=True, exist_ok=True)
    sidecar = output_dir / "net_class_map.json"
    # A fresh output directory must check the same widths and layer choices
    # as the released project. Preserve local overrides on subsequent runs.
    authored = Path(__file__).with_name("output") / sidecar.name
    source = sidecar if sidecar.is_file() else authored
    data = json.loads(source.read_text()) if source.is_file() else {}
    for net, amps in AMPACITY_TARGETS_A.items():
        entry = data.setdefault(net, {"name": "Power", "priority": 1, "trace_width": 0.25})
        entry["target_ampacity"] = amps
    sidecar.write_text(json.dumps(data, indent=2))
    print(f"   Declared target_ampacity on {', '.join(AMPACITY_TARGETS_A)}: {sidecar}")


def route_pcb(input_path: Path, output_path: Path) -> bool:
    """Route all twelve physical nets, apply reviewed escapes, require native DRC.

    Uses the standalone CLI parser until the main parser exposes --no-auto-pour
    (issue #4988). The seed and iteration budget are shared with route_demo.py.
    """
    print("\n" + "=" * 60)
    print("Routing PCB...")
    print("=" * 60)

    skip_nets = []  # Revision B routes both power rails explicitly.

    cmd = [
        sys.executable,
        "-m",
        "kicad_tools.cli.route_cmd",
        str(input_path),
        "--output",
        str(output_path),
        "--strategy",
        "negotiated",
        "--iterations",
        "30",
        # Issue #3799: route under an ITERATION budget instead of the
        # per-net WALL-CLOCK cutoff.  --seed only seeds Python's global
        # random; it does NOT control the per-net A* deadline checked in
        # the C++ loop.  On a loaded machine that wall-clock budget fires
        # mid-search and the net lands less copper -- same seed, different
        # copper.  --deterministic-budget (#3538) disables the per-net
        # wall-clock cutoff and pins a fixed node-expansion backstop, so
        # the seed-42 re-route is byte-identical (UUID-normalized) across
        # machines.  --timeout below is retained only as a SAFETY backstop
        # (the normalizer warns if it would bind).
        #
        # Issue #5587: 240s was measured firing on a contended host even
        # with --deterministic-budget -- the outer stage deadline is still
        # WALL-CLOCK, so it can bind before the negotiated loop's own
        # best-stall-patience early-stop does, reintroducing host-load
        # dependence.  Raised to 900s (well beyond the ~30-100s a quiet
        # host needs) so the iteration budget, not the wall clock, is what
        # bounds the work in practice.
        "--deterministic-budget",
        "--timeout",
        "900",
        "--seed",
        "42",
        "--no-auto-pour",
        "--no-auto-layers",
        "--grid",
        "0.1",
        # Issue #3112: pass the manufacturer through so the post-route
        # ``drc_verify_and_nudge`` sweep can consult
        # ``via_in_pad_supported`` and slide any same-net via-in-pad
        # escape vias off the offending pad.  The default jlcpcb profile
        # does NOT support via-in-pad, so this is the case that exercises
        # the new sweep.
        "--manufacturer",
        "jlcpcb",
    ]

    # Issue #3799: pin PYTHONHASHSEED for the route subprocess so any
    # string-keyed dict/set iteration in the negotiated router is
    # reproducible across runner environments (CPython randomizes string
    # hashing per-process otherwise).  Combined with --seed 42 +
    # --deterministic-budget this makes the full pipeline deterministic,
    # not just the A* loop.  Mirrors board-07's convention.
    env = os.environ.copy()
    env["PYTHONHASHSEED"] = "42"

    print(f"\n1. Input: {input_path}")
    print(f"   Output: {output_path}")
    print(f"   Skipping nets: {skip_nets}")
    print(f"   Command: PYTHONHASHSEED={env['PYTHONHASHSEED']} {' '.join(cmd)}")
    print("\n2. Routing...")

    result = subprocess.run(cmd, capture_output=False, text=True, env=env)

    if not output_path.exists():
        print(f"\n   ERROR: ``kct route`` did not produce {output_path}", file=sys.stderr)
        return False

    # Issue #6427: exit 0 is the only success.  ``kct route`` exits 3 when
    # either DRC engine finds a violation in its own copper; finalize's
    # report-driven via repair used to quietly move that copper until DRC
    # passed, hiding a router defect behind a board-local edit.  A non-zero
    # exit now stops the recipe before finalize ever sees the board.
    if result.returncode != 0:
        print(
            f"\n   ERROR: ``kct route`` exited with code {result.returncode}; "
            "board 02 requires a clean route (exit 0) and does not repair "
            "router DRC violations after the fact",
            file=sys.stderr,
        )
        return False

    print("\n   SUCCESS: ``kct route`` reports all signal nets routed!")

    from finalize_routing import finalize_routing

    return finalize_routing(output_path, input_path.with_suffix(".kicad_sch"))


def run_drc(pcb_path: Path) -> bool:
    """Run DRC on the PCB.

    Issue #3779: pass ``--allow-incomplete`` (mirroring boards 00/01's
    ``run_drc``) because this DRC pass runs BEFORE
    ``export_manufacturing_bundle`` writes ``output/manufacturing/
    manifest.json`` and BEFORE ``write_lvs_report`` writes ``output/
    lvs.json``.  Without the opt-in the Manifest/LVS meta sub-checks
    (#3755) report ``NOT RUN`` (-> Overall INCOMPLETE -> exit 2) and the
    recipe would fail here on a fresh regen even though DRC itself passes.
    LVS is run separately by ``write_lvs_report`` further down the recipe.
    """
    print("\n" + "=" * 60)
    print("Running DRC (via kct check)...")
    print("=" * 60)

    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "kicad_tools.cli",
                "check",
                str(pcb_path),
                "--allow-incomplete",
            ],
            capture_output=True,
            text=True,
        )

        if result.stdout:
            for line in result.stdout.strip().split("\n"):
                print(f"   {line}")

        if result.returncode == 0:
            return True
        else:
            if result.stderr:
                print(f"\n   Error: {result.stderr}")
            return False

    except Exception as e:
        print(f"\n   Error running DRC: {e}")
        return False


def export_manufacturing_bundle(routed_path: Path, output_dir: Path) -> bool:
    """Stage Gerbers, drills, BOM, CPL, reports and a manifest for inspection.

    The registered package_release.py workflow publishes the release after
    checking warning review, artifacts and the other readiness requirements.
    """
    print("\n" + "=" * 60)
    print("Exporting manufacturing bundle...")
    print("=" * 60)

    mfg_dir = output_dir / CANDIDATE_DIRNAME
    if mfg_dir.exists():
        shutil.rmtree(mfg_dir)
    cmd = [
        sys.executable,
        "-m",
        "kicad_tools.cli",
        "export",
        str(routed_path),
        "--output",
        str(mfg_dir),
        "--mfr",
        "jlcpcb",
        "--spec",
        str(Path(__file__).resolve().parent / "project.kct"),
        "--skip-preflight",
    ]
    print(f"\n   Command: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.stdout:
        for line in result.stdout.strip().split("\n")[-15:]:
            print(f"   {line}")
    if result.returncode != 0:
        if result.stderr:
            print(f"\n   Error: {result.stderr}")
        return False
    manifest = mfg_dir / "manifest.json"
    if manifest.exists():
        print(f"\n   Manifest: {manifest}")
        return True
    print("\n   WARNING: manifest.json not produced")
    return False


# =============================================================================
# Main Entry Point
# =============================================================================


def main() -> int:
    """Main entry point."""
    # Precondition (#4539): refuse to mutate a board that carries no captured
    # intent.  Anchored on ``__file__`` -- NOT ``Path.cwd()`` and NOT the
    # output dir -- because CI invokes this recipe from the repo root with an
    # out-of-tree output dir, so a cwd-anchored search would find nothing and
    # fire spuriously.  Advisory by default (L1: project.kct exists, is
    # non-empty, and parses); ``KCT_REQUIRE_SPEC=1`` upgrades it to a hard L2
    # gate that exits non-zero BEFORE any file is written.
    require_spec(__file__)

    if len(sys.argv) > 1:
        output_dir = Path(sys.argv[1])
    else:
        output_dir = Path(__file__).parent / "output"

    try:
        # Step 1: Create project file
        project_path = create_project(output_dir, "charlieplex_3x3")

        # Step 2: Create schematic
        sch_path = create_charlieplex_schematic(output_dir)

        # Step 3: Run ERC
        erc_success = run_erc(sch_path)

        # Step 4: Create PCB
        pcb_path = create_charlieplex_pcb(output_dir)

        # Step 4.1: Copy schematic pin names/electrical types onto the pads
        # (issues #5985, #6025), as KiCad's "Update PCB from Schematic" does.
        # The router appends its tracks to this text, so the routed PCB
        # inherits the ``(pintype ...)`` evidence ``kct detect-mistakes``
        # reads for rails.
        annotation = annotate_pcb_file_pintypes(pcb_path, sch_path)
        assert not annotation.missing_pads, annotation.missing_pads
        print(f"   Pad pin types annotated: {annotation.annotated}")

        # Step 5: Route PCB
        routed_path = output_dir / "charlieplex_3x3_routed.kicad_pcb"
        route_success = route_pcb(pcb_path, routed_path)
        drop_router_sidecars(routed_path)
        declare_ampacity_targets(output_dir)

        # Finalization can reject physical DRC failures as well as incomplete
        # routing. Preserve the actual preceding diagnostic instead of assuming
        # the router's wall-clock safety backstop caused the failure.
        if not route_success:
            raise RuntimeError(
                "Board02 routing/finalization failed; see the route and native DRC "
                "diagnostics above. The PCB has not qualified for manufacturing export."
            )

        # Step 5.6 (#8532 / #8759): global fiducials and a board-ID silkscreen
        # (the default-on ``fiducials_missing`` / ``board_id_missing`` rules).
        # Board 02 has no pours, so nothing needs refilling afterwards; the
        # board-ID template reads ``rev`` from the PCB's title block.
        from kicad_tools.cli.pcb_add_board_info import run_add_board_info
        from kicad_tools.cli.pcb_add_fiducials import run_add_fiducials

        if run_add_fiducials(routed_path, sides="populated") != 0:
            raise RuntimeError("pcb add-fiducials failed")
        # Issue #11381: the placer's bottom-right site sat inside the
        # ``tht_smd_spacing`` band of J2.5; seat it clear before the board-ID
        # silkscreen is placed.
        clear_fiducial_tht_spacing(routed_path)
        if run_add_board_info(routed_path, auto=True) != 0:
            raise RuntimeError("pcb add-board-info failed")

        # Step 5.7 (#9800 / #9795 phase 4): legalise the silkscreen through
        # the shared default pass -- the same ``legalize_silk`` the route
        # step already ran, re-applied after every copper edit (finalize,
        # cleanup, fiducials) so the drilled holes it clips against are the
        # shipped ones.  Retires the board-local clip/reference commands of
        # #9467/#9061; nothing is acknowledged away.
        from kicad_tools.cli.silk_default_pass import run_default_silk_pass

        silk_pass = run_default_silk_pass(routed_path, mfr="jlcpcb")
        if silk_pass is None or not silk_pass["applied"] or silk_pass["unresolved"]:
            raise RuntimeError(f"Board02 silk legalisation failed: {silk_pass}")

        # Step 5.8 (#9467): ship the release cleanup chain's fixed point --
        # last board-writing step, so the serializers the packaging run will
        # replay (optimize-traces, the refill) find nothing to rewrite and
        # the committed renders keep matching the shipped board.
        stabilize_release_copper(routed_path)

        # Step 6: Run DRC
        drc_success = run_drc(routed_path)

        # Step 6.5: LVS (#3779) -- assert the routed PCB's nets match the
        # schematic's design intent via the shared
        # ``kicad_tools.lvs.write_lvs_report`` helper.  Board 02 is verified
        # clean on both the copper-extracted and label-based comparators, so
        # it hard-gates on both (``require_clean=True``): a dirty result
        # raises ``BoardNetlistMismatch`` and the recipe exits non-zero.
        # Writes ``output/lvs.json`` so ``kct board-metrics`` surfaces
        # ``lvs_clean: true`` and the gallery LVS chip turns green.
        copper_clean, label_clean = write_lvs_report(
            sch_path,
            routed_path,
            output_dir,
            require_clean=True,
            run_copper=True,
            run_label=True,
        )
        lvs_success = copper_clean and label_clean

        # Stage a candidate for manufacturing review.
        mfg_success = export_manufacturing_bundle(routed_path, output_dir)

        # Issue #3912: derive BOTH the SUMMARY and the exit code from ONE
        # shared PipelineGateResult so they can never diverge.  The gate's
        # DRC leg is AUTHORITATIVE -- it runs ``kicad-cli pcb drc
        # --refill-zones`` (run_geometric_drc) from scratch, catching copper
        # shorts the stale-zone-fill ``kct check`` engine misses -- and the
        # recipe's own ``run_drc`` verdict (``drc_success``) is threaded in
        # as ``supplemental_drc_ok`` so it can only TIGHTEN the DRC verdict.
        # Board 02 routes fully (the fast-fail above already raised on a
        # partial route) with no allowance; its copper-LVS verdict
        # (``lvs_success``) is the LVS leg.  Board 02 is manufacturable-clean,
        # so the gate passes and the recipe exits 0.
        gate = evaluate_pipeline_gate(
            routed_path,
            route_ok=route_success,
            route_allowance=0,
            lvs_ok=lvs_success,
            export_ok=mfg_success,
            supplemental_drc_ok=drc_success,
            supplemental_reason=(
                "kct check reported error-level DRC findings (see DRC output above)"
            ),
        )

        # Summary
        print("\n" + "=" * 60)
        print("SUMMARY")
        print("=" * 60)
        print(f"\nOutput directory: {output_dir.absolute()}")
        print("\nGenerated files:")
        print(f"  1. Project: {project_path.name}")
        print(f"  2. Schematic: {sch_path.name}")
        print(f"  3. PCB (unrouted): {pcb_path.name}")
        print(f"  4. PCB (routed): {routed_path.name}")
        print("\nResults:")
        print(f"  ERC: {'PASS' if erc_success else 'FAIL'}")
        for line in gate.summary_lines():
            print(line)
        print("\nCharlieplex LED mapping:")
        print("  LED   Anode    Cathode")
        for led_conn in LED_CONNECTIONS:
            print(f"  {led_conn.ref}    {led_conn.anode_node}  {led_conn.cathode_node}")

        # #3912: the exit code derives from the SAME PipelineGateResult that
        # drove the SUMMARY above (route / DRC / LVS legs).  ERC remains an
        # independent gating leg.  (``write_lvs_report`` already raises on a
        # dirty LVS so a False ``lvs_ok`` here would mean LVS short-circuited.)
        if erc_success and gate.passed:
            print(f"\nCandidate bundle is in {output_dir / CANDIDATE_DIRNAME}")
            print("Publish the reviewed board through package_release.py.")
            return 0
        return 1

    except Exception as e:
        print(f"\nError: {e}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
