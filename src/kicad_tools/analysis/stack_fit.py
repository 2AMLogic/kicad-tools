"""Project installed component and wire envelopes into one facing-board cavity."""

from __future__ import annotations

import csv
import math
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from shapely import STRtree, affinity, multipoints, shortest_line  # type: ignore[import-untyped]
from shapely.geometry import LineString, Point, Polygon, box  # type: ignore[import-untyped]
from shapely.geometry.base import BaseGeometry  # type: ignore[import-untyped]

from kicad_tools.pcb.reinforcement_sidecar import fitted_centerline_export, load_wires, sidecar_path
from kicad_tools.physics.wire_gauge import bare_copper_diameter_mm, supported_gauges
from kicad_tools.router.current_paths import discover_current_paths_sidecar, load_current_path_specs
from kicad_tools.schema.pcb import PCB, Footprint
from kicad_tools.validate.package_envelope import (
    ModelTransform,
    StepError,
    _is_hidden,
    _portable,
    projected_step_solids,
)

from .stack_fit_spec import XYZ, BoardSpec, Envelope, StackSpec, Wire


@dataclass
class Piece:
    reference: str
    kind: str
    xy: BaseGeometry
    projection: float
    # The projected footprint is every point within this radius of xy.
    radius_mm: float = 0

    def search_bounds(self) -> BaseGeometry:
        if not self.radius_mm:
            return self.xy
        x0, y0, x1, y1 = self.xy.bounds
        r = self.radius_mm
        return box(x0 - r, y0 - r, x1 + r, y1 + r)

    def overlap_witness(self, other: Piece) -> Point | None:
        total_radius = self.radius_mm + other.radius_mm
        if not total_radius:
            overlap = self.xy.intersection(other.xy)
            return None if overlap.is_empty else overlap.representative_point()
        # The shortest connector joins the two unexpanded geometries. Dividing
        # it in proportion to their radii gives a point inside both footprints.
        connector = shortest_line(self.xy, other.xy)
        if connector.length > total_radius:
            return None
        return connector.interpolate(self.radius_mm / total_radius, normalized=True)


@dataclass
class Board:
    spec: BoardSpec
    label: str
    pcb: PCB
    thickness: float
    pieces: list[Piece] = field(default_factory=list)
    missing: list[dict[str, str]] = field(default_factory=list)
    unbounded: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def assembly(self, geometry: BaseGeometry) -> BaseGeometry:
        """Sheet mm -> y-up XY -> proper 180-degree flip -> in-plane rotation."""
        t = self.spec.transform
        xy = affinity.translate(geometry, -t.origin_mm[0], -t.origin_mm[1])
        xy = affinity.scale(
            xy, -1 if t.flip_axis == "y" else 1, 1 if t.flip_axis == "x" else -1, origin=(0, 0)
        )
        xy = affinity.rotate(xy, t.rotate_deg, origin=(0, 0))
        return affinity.translate(xy, *t.translate_mm)

    def component(
        self, fp: Footprint, local: BaseGeometry, height: float, radius_mm: float = 0
    ) -> None:
        if height <= 0:
            return
        # Footprint-local sheet axes already include the back-side pad mirror.
        xy = affinity.rotate(local, -fp.rotation, origin=(0, 0))
        ox, oy = self.pcb.board_origin
        sheet = affinity.translate(xy, ox + fp.position[0], oy + fp.position[1])
        self.pieces.append(
            Piece(fp.reference, "component", self.assembly(sheet), height, radius_mm)
        )

    def finding(self, target: list[dict[str, str]], reference: str, reason: str) -> None:
        target.append({"board": self.label, "reference": reference, "reason": reason})


def _envelope_shape(env: Envelope, fp: Footprint) -> BaseGeometry:
    center = env.center_mm
    if center == "pad_center":
        if not fp.pads:
            raise ValueError(f"{fp.reference}: pad_center needs at least one pad")
        center = (
            sum(p.position[0] for p in fp.pads) / len(fp.pads),
            sum(p.position[1] for p in fp.pads) / len(fp.pads),
        )
    shape: BaseGeometry
    if env.radius_mm is not None:
        shape = Point(0, 0)
    elif env.size_mm is not None:
        w, h = env.size_mm
        shape = box(-w / 2, -h / 2, w / 2, h / 2)
    else:
        shape = Polygon(env.points_mm)
        if shape.area <= 0 or not shape.is_valid:
            raise ValueError(f"{fp.reference}: invalid polygon envelope")
    return affinity.translate(shape, *center)


def _components(board: Board, pcb_path: Path, inputs: set[Path]) -> None:
    @lru_cache(maxsize=32)
    def measure(path: Path, transform: ModelTransform, opposite: bool):
        return [
            (multipoints(points).convex_hull, height)
            for points, height in projected_step_solids(path, transform, opposite, board.thickness)
        ]

    refs = {fp.reference for fp in board.pcb.footprints}
    libraries = {fp.name for fp in board.pcb.footprints}
    for env in board.spec.envelopes:
        unknown = set(env.references) - refs
        if unknown or (env.lib_id and env.lib_id not in libraries):
            raise ValueError(
                f"{board.label}: unknown envelope selector {sorted(unknown) or env.lib_id}"
            )
    for fp in board.pcb.footprints:
        opposite = fp.layer != board.spec.facing_surface
        tht = fp.attr == "through_hole" or any(p.type == "thru_hole" for p in fp.pads)
        nodes = fp._sexp_node.find_all("model") if fp._sexp_node is not None else []
        models = []
        for node in nodes:
            raw = str(node.get_first_atom() or "")
            path = None
            if _portable(raw):
                expanded = raw.replace("${KIPRJMOD}", str(pcb_path.parent)).replace(
                    "$(KIPRJMOD)", str(pcb_path.parent)
                )
                path = pcb_path.parent / expanded
                inputs.add(path)
            if not _is_hidden(node):
                models.append((node, raw, path))
        if fp.dnp:
            continue
        declared_bound = False
        replaces_model = False
        for env in board.spec.envelopes:
            if fp.reference not in env.references and fp.name != env.lib_id:
                continue
            height = env.projection_mm
            if height is None:
                if opposite and env.tail_depth_mm is not None:
                    height = env.tail_depth_mm - board.thickness
                elif not opposite:
                    height = env.body_height_mm
            if height is not None:
                board.component(fp, _envelope_shape(env, fp), height, env.radius_mm or 0)
                declared_bound = True
                replaces_model |= env.mode == "replace"
        if replaces_model:
            continue
        protrudes = False
        requires_model = not opposite or tht or declared_bound
        if not models and requires_model:
            board.finding(
                board.missing, fp.reference, "no visible STEP model or replacement envelope"
            )
        for node, raw, path in models:
            if path is None:
                if requires_model:
                    board.finding(board.missing, fp.reference, f"non-portable model: {raw}")
                continue
            try:
                solids = measure(path, ModelTransform.from_node(node), opposite)
            except (StepError, OSError) as exc:
                if requires_model:
                    reason = exc.strerror if isinstance(exc, OSError) else str(exc)
                    board.finding(board.missing, fp.reference, f"{raw}: {reason}")
                continue
            for xy, height in solids:
                if fp.layer != "B.Cu":
                    xy = affinity.scale(xy, 1, -1, origin=(0, 0))
                board.component(fp, xy, height)
                protrudes = True
        if opposite and tht and not (protrudes or declared_bound):
            board.finding(
                board.unbounded, fp.reference, "no installed lead bound or STEP protrusion"
            )


def _csv_samples(path: Path) -> tuple[list[XYZ], bool]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = [row for row in csv.reader(stream) if row and any(v.strip() for v in row)]
    if not rows:
        raise ValueError(f"{path}: empty wire CSV")
    header = [c.strip().lower() for c in rows[0]]
    back = "depth_below_back_mm" in header
    names = ("board_x_mm", "board_y_mm", "depth_below_back_mm") if back else ("x", "y", "z")
    if all(c in header for c in names):
        cols = [header.index(c) for c in names]
        rows = rows[1:]
    elif all(len(row) == 3 for row in rows):
        cols = [0, 1, 2]
    else:
        raise ValueError(f"{path}: expected three numeric columns or an XYZ header")
    points: list[XYZ] = []
    for row in rows:
        try:
            x, y, z = (float(row[i]) for i in cols)
        except (ValueError, IndexError) as exc:
            raise ValueError(f"{path}: invalid wire sample {row}") from exc
        if not all(map(math.isfinite, (x, y, z))):
            raise ValueError(f"{path}: non-finite wire sample")
        points.append((x, y, z))
    if len(points) < 2:
        raise ValueError(f"{path}: wire needs at least two samples")
    return points, back


def _radius(wire: Wire, fitted_diameter: float | None = None) -> float:
    if wire.radius_mm is not None:
        return wire.radius_mm
    if wire.gauge_awg is not None:
        if wire.gauge_awg in supported_gauges():
            return bare_copper_diameter_mm(wire.gauge_awg) / 2
        # Formed leads can use finer stock than the reinforcement planner.
        return 0.127 * math.pow(92.0, (36 - wire.gauge_awg) / 39) / 2
    diameter = wire.diameter_mm or fitted_diameter
    if diameter is None or diameter <= 0 or not math.isfinite(diameter):
        raise ValueError("wire needs a positive diameter")
    return diameter / 2


def _segments(board: Board, name: str, path: list[XYZ], radius: float) -> None:
    for p, q in pairwise(path):
        height = max(p[2], q[2])
        if height <= 0:
            continue
        # Both Zs include the wire envelope. Clip a segment entering the cavity.
        if min(p[2], q[2]) < 0:
            f = p[2] / (p[2] - q[2])
            cross = (p[0] + f * (q[0] - p[0]), p[1] + f * (q[1] - p[1]), 0.0)
            if p[2] < 0:
                p = cross
            else:
                q = cross
        xy = Point(p[:2]) if p[:2] == q[:2] else LineString([p[:2], q[:2]])
        board.pieces.append(Piece(name, "wire", board.assembly(xy), height, radius))


def _formed(board: Board, wire: Wire, root: Path, inputs: set[Path]) -> None:
    back_depth = False
    if wire.csv is not None:
        source = root / wire.csv
        inputs.add(source)
        samples, back_depth = _csv_samples(source)
    else:
        assert wire.samples is not None
        samples = wire.samples
    name = wire.name or wire.csv
    if not name:
        raise ValueError("inline wire samples need a name")
    radius = _radius(wire) + wire.allowance_mm
    points: list[XYZ] = []
    for x, y, z in samples:
        if wire.frame == "board_3d":
            ox, oy = board.pcb.board_origin
            x, y = ox + x, oy - y
        if back_depth:
            if z < 0:
                raise ValueError("depth_below_back_mm must be non-negative")
            z = z if board.spec.facing_surface == "B.Cu" else -board.thickness - z
        elif wire.frame == "board_3d" and board.spec.facing_surface == "B.Cu":
            z = -board.thickness - z
        points.append((x, y, z + radius))
    _segments(board, name, points, radius)


class _FittedPoint(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    x: float
    y: float


class _FittedWire(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    net: str
    layer: str
    status: Literal["verified", "proposed", "unknown"]
    diameter_mm: float | None = None
    centerline: list[_FittedPoint] | None = Field(default=None, min_length=2)


class _Export(BaseModel):
    units: Literal["mm"]
    datum: Literal["sheet-absolute"]
    wires: list[_FittedWire]


def _fitted(board: Board, pcb_path: Path, root: Path, inputs: set[Path]) -> None:
    sidecar = sidecar_path(pcb_path)
    inputs.add(sidecar)
    if board.spec.fitted_centerline_export:
        source = root / board.spec.fitted_centerline_export
        inputs.add(source)
        export = _Export.model_validate_json(source.read_bytes())
    elif sidecar.is_file():
        current = discover_current_paths_sidecar(pcb_path)
        specs = []
        if current is not None:
            inputs.add(current)
            specs = load_current_path_specs(current)
        wires = load_wires(sidecar)
        if not all(isinstance(w, dict) for w in wires):
            raise ValueError(f"{sidecar}: expected wire objects")
        export = _Export.model_validate(fitted_centerline_export(board.pcb, specs, wires))
    else:
        export = _Export(units="mm", datum="sheet-absolute", wires=[])
    declared = {w.net: w for w in board.spec.wires if w.net is not None}
    installed = [
        w for w in export.wires if w.layer == board.spec.facing_surface and w.status != "proposed"
    ]
    names = {w.name or w.csv for w in board.spec.wires if w.net is None}
    if len(names) != sum(w.net is None for w in board.spec.wires):
        raise ValueError(f"{board.label}: duplicate formed wire name")
    if len(declared) != sum(w.net is not None for w in board.spec.wires):
        raise ValueError(f"{board.label}: duplicate fitted net declaration")
    counts: Counter[str] = Counter()
    totals = Counter(w.net for w in installed)
    for record in installed:
        wire = declared.get(record.net)
        counts[record.net] += 1
        name = (wire.name if wire else None) or record.net
        if totals[record.net] > 1:
            name += f"[{counts[record.net]}]"
        if name in names:
            raise ValueError(f"{board.label}: duplicate wire name {name!r}")
        names.add(name)
        if record.status == "unknown" or not record.centerline:
            board.finding(board.unbounded, name, "installed centreline unknown")
        elif wire is None or wire.projection_mm is None:
            board.finding(board.unbounded, name, "installed wire has no height bound")
        else:
            try:
                r = _radius(wire, record.diameter_mm)
            except ValueError as exc:
                board.finding(board.unbounded, name, str(exc))
                continue
            points = [(p.x, p.y, wire.projection_mm + wire.allowance_mm) for p in record.centerline]
            _segments(board, name, points, r + wire.allowance_mm)
    if unmatched := declared.keys() - totals.keys():
        raise ValueError(f"{board.label}: no installed facing wire for {sorted(unmatched)}")


def _load(spec: BoardSpec, key: str, root: Path, inputs: set[Path]) -> Board:
    path = root / spec.pcb
    inputs.add(path)
    pcb = PCB.load(path)
    stackup = pcb.setup.stackup if pcb.setup else []
    thickness = (
        spec.board_thickness_mm or pcb.general_thickness or sum(s.thickness for s in stackup)
    )
    board = Board(spec, spec.label or key, pcb, thickness or 1.6)
    if not thickness:
        board.notes.append(f"{board.label}: using default board thickness 1.6 mm")
    _components(board, path, inputs)
    for wire in spec.wires:
        if wire.net is None:
            _formed(board, wire, root, inputs)
    _fitted(board, path, root, inputs)
    return board


def analyze_stack(path: Path, *, output: Path | None = None) -> dict[str, Any]:
    path = path.resolve()
    spec = StackSpec.model_validate_json(path.read_bytes())
    inputs = {path}
    a = _load(spec.board_a, "board_a", path.parent, inputs)
    b = _load(spec.board_b, "board_b", path.parent, inputs)
    if output is not None and any(
        output.resolve() == p.resolve() or (output.exists() and p.exists() and output.samefile(p))
        for p in inputs
    ):
        raise ValueError("output path aliases a stack input")
    pairs: dict[tuple[str, ...], dict[str, Any]] = {}
    index = STRtree([part.search_bounds() for part in b.pieces])
    for left in a.pieces:
        for match in sorted(index.query(left.search_bounds())):
            right = b.pieces[match]
            key = left.kind, left.reference, right.kind, right.reference
            gap = spec.face_to_face_mm - (left.projection + right.projection)
            if key in pairs and pairs[key]["gap_mm"] <= gap:
                continue
            witness = left.overlap_witness(right)
            if witness is None:
                continue
            pairs[key] = {
                "a": {"board": a.label, "reference": left.reference, "kind": left.kind},
                "b": {"board": b.label, "reference": right.reference, "kind": right.kind},
                "xy_mm": [witness.x, witness.y],
                "projection_a_mm": left.projection,
                "projection_b_mm": right.projection,
                "gap_mm": gap,
            }
    missing = a.missing + b.missing
    unbounded = a.unbounded + b.unbounded
    return {
        "version": 1,
        "face_to_face_mm": spec.face_to_face_mm,
        "overlaps": sorted(pairs.values(), key=lambda p: p["gap_mm"]),
        "coverage": {
            "status": "incomplete" if missing or unbounded else "complete",
            "missing_models": missing,
            "unbounded_leads": unbounded,
        },
        "notes": a.notes + b.notes,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Face-to-face distance {report['face_to_face_mm']:g} mm",
        f"Coverage {report['coverage']['status']}",
    ]
    for row in report["overlaps"]:
        a, b = row["a"], row["b"]
        x, y = row["xy_mm"]
        lines.append(
            f"{a['board']} {a['reference']} ({a['kind']}) / {b['board']} {b['reference']} ({b['kind']})"
            f" at ({x:.4f}, {y:.4f}) mm: projections {row['projection_a_mm']:.4f} +"
            f" {row['projection_b_mm']:.4f} mm, gap {row['gap_mm']:.4f} mm"
        )
    if not report["overlaps"]:
        lines.append("No overlapping pairs")
    for key in ("missing_models", "unbounded_leads"):
        for f in report["coverage"][key]:
            lines.append(f"{key}: {f['board']} {f['reference']}: {f['reason']}")
    return "\n".join(lines + report["notes"]) + "\n"
