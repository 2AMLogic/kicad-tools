#!/usr/bin/env python3
"""``kct repair-plane-split``: join a split pour by moving a signal span to the
other outer layer (Issue #11100).

``kct check``'s ``plane_split`` advisory reports a pour that other nets'
tracks cut into several pad-bearing pieces.  This command repairs it from the
board's own geometry (:mod:`kicad_tools.drc.repair_plane_split`): the shortest
span of a foreign net's track that, moved to the other outer layer between two
vias, joins pieces -- or a layer-change via with one track on each outer layer,
relocated along its own track with its back track re-routed from its anchor
(Issue #11283).  Nothing is hand-picked, and every transfer is refereed on
the saved, refilled board before it is kept:

* native DRC (``kicad-cli pcb drc`` on the saved, refilled board): a transfer
  that raises any violation count or the number of opens is put back;
* the plotted contact groups: KiCad's fill can fragment around thermal reliefs
  where the geometric pieces do not, so a transfer whose refilled board plots
  one more contact region than before is put back;
* ``kct check``'s own rule set (``--mfr``, default ``jlcpcb``): a transfer that
  raises any rule's finding count is put back.

Two further moves are derived from the board when no span rejoins the pieces
(Issue #11306): a signal run that leaves a through-hole pad moves whole,
anchored on the pad, and a differential-pair member's layer-change via slides
along its own track -- kept only when the slide leaves the net's copper length
unchanged. The referee checks the slide alone if it joins the pieces, or
together with the transfer it enables. Without a working kicad-cli nothing is edited.  The output
board is saved with its zones refilled, and the report shows the contacts of
every plotted region before and after, so the improvement is read off the
fill KiCad will plot, not only off the geometric model.

Exit status: 0 when every split is repaired (or there was none), 2 when
splits remain or the board could not be refereed.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import tempfile
from collections import Counter
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kicad_tools.drc.repair_plane_split import (
    DEFAULT_MAX_SPAN_MM,
    DEFAULT_MAX_TRANSFERS,
    PlaneSplitResult,
    repair_plane_splits,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from kicad_tools.drc.repair_plane_split import Referee, TransferSpan
    from kicad_tools.schema.pcb import PCB

#: The one violation type that describes the environment, not the board (issue #6962).
_ENVIRONMENT_ONLY = frozenset({"lib_footprint_issues"})


def add_repair_plane_split_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``repair-plane-split`` arguments to ``parser``."""
    parser.add_argument("pcb", help="Path to .kicad_pcb file")
    parser.add_argument(
        "-o",
        "--output",
        dest="output",
        help=(
            "Output file path (default: overwrite input PCB). The output is refilled under the "
            "input's project rules; copy its .kicad_pro/.kicad_dru beside it to keep them."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan and report the transfers (geometric gates only) without editing the board",
    )
    parser.add_argument(
        "--format", choices=["text", "json"], default="text", help="Output format (default: text)"
    )
    parser.add_argument(
        "--mfr",
        default="jlcpcb",
        help="Manufacturer whose rules score kct check's findings (default: jlcpcb)",
    )
    parser.add_argument(
        "--layers",
        type=int,
        default=None,
        help="Number of copper layers for the manufacturer rules (default: the board's)",
    )
    parser.add_argument(
        "--max-transfers",
        type=int,
        default=DEFAULT_MAX_TRANSFERS,
        help=f"Transfers to keep at most (default: {DEFAULT_MAX_TRANSFERS})",
    )
    parser.add_argument(
        "--max-span-mm",
        type=float,
        default=DEFAULT_MAX_SPAN_MM,
        help=f"Longest span of track one transfer moves, in mm (default: {DEFAULT_MAX_SPAN_MM})",
    )
    parser.add_argument(
        "--net",
        action="append",
        default=None,
        dest="nets",
        help="Only this signal net may be transferred (repeatable; default: every net)",
    )
    parser.add_argument(
        "--exclude-net",
        action="append",
        default=None,
        dest="exclude_nets",
        help="Never transfer this signal net (repeatable)",
    )
    parser.add_argument(
        "--no-rule-set",
        action="store_true",
        help="Referee transfers with native DRC only, not kct check's rule set",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress progress output")


# ---------------------------------------------------------------------------
# Referee
# ---------------------------------------------------------------------------


def _with_sidecars(probe: Path, rules_from: Path) -> Path:
    """``probe``, with ``rules_from``'s project sidecars copied beside it."""
    for suffix in (".kicad_pro", ".kicad_dru"):
        sidecar = rules_from.with_suffix(suffix)
        target = probe.with_suffix(suffix)
        if sidecar.exists() and sidecar.resolve() != target.resolve():
            shutil.copy2(sidecar, target)
    return probe


def native_counts(board: Path, *, refill: bool = True) -> dict[str, int] | None:
    """kicad-cli's violation types and opens on ``board``; ``None`` if it cannot run.

    ``refill`` passes ``--refill-zones`` (the fills are brought up to date in
    memory, the file is not saved).  With it off the board is checked as
    written -- what a saved, refilled board plots.
    """
    from kicad_tools.cli.runner import run_drc

    try:
        with tempfile.TemporaryDirectory(prefix="kct_planedrc_") as td:
            report = Path(td) / "drc.json"
            run_drc(
                board,
                output_path=report,
                format="json",
                schematic_parity=False,
                refill_zones=refill,
            )
            if not report.exists():
                return None
            data = json.loads(report.read_text())
    except Exception:  # noqa: BLE001 - an unavailable referee is a refusal, not a crash
        return None
    counts: Counter[str] = Counter(
        str(v.get("type", ""))
        for v in data.get("violations", [])
        if v.get("type") not in _ENVIRONMENT_ONLY
    )
    counts["unconnected"] = len(data.get("unconnected_items", []))
    return dict(counts)


def rule_set_counts(
    board: Path, *, manufacturer: str | None, layers: int | None, pcb: PCB | None = None
) -> dict[str, int]:
    """Count findings on the supplied copper using ``board``'s project rules."""
    from kicad_tools.cli.check_cmd import build_check_rule_set, run_check_rule_set

    rule_set = build_check_rule_set(board, manufacturer=manufacturer, layers=layers, pcb=pcb)
    results = run_check_rule_set(rule_set)
    counts: Counter[str] = Counter(
        f"kct:{v.rule_id}"
        for v in results.violations
        if v.rule_id and not getattr(v, "waived", False)
    )
    return dict(counts)


def make_referee(
    board: Path,
    *,
    rules_from: Path | None = None,
    manufacturer: str | None = None,
    layers: int | None = None,
    rule_set: bool = True,
    refiller: Callable[[Path], bool] | None = None,
) -> Referee:
    """Score a candidate board with native DRC and (unless ``rule_set`` is off) ``kct check``.

    The candidate is saved to a scratch copy and its zones refilled there
    first, so both halves judge the saved, refilled board -- never the input's
    committed fills against new copper (that is the stale-fill phantom
    ``clearance_*_zone`` findings fix-drc also refills away before a re-check).
    ``refiller`` is the refill (``run_refill_zones(..., require_save=True)`` by
    default; tests substitute it).
    """
    from kicad_tools.cli.runner import run_refill_zones
    from kicad_tools.schema.pcb import PCB

    source = (rules_from or board).absolute()
    refill = refiller or (lambda probe: run_refill_zones(probe, require_save=True).success)

    def referee(candidate: PCB) -> dict[str, int] | None:
        path, source_path = candidate._path, candidate._source_path
        try:
            with tempfile.TemporaryDirectory(prefix="kct_planeref_") as td:
                probe = Path(td) / board.name
                _with_sidecars(probe, source)
                candidate.save(probe)
                if not refill(probe):
                    return None
                score = native_counts(probe, refill=False)
                if score is None:
                    return None
                score = dict(score)
                # The plotted contact groups (Issue #11100): KiCad's fill can
                # fragment around thermal reliefs where the geometric pieces
                # do not, so a transfer must not raise the number of plotted
                # regions either.
                refilled = PCB.load(probe)
                score["plotted_regions"] = sum(
                    len(regions) for regions in plotted_contacts(refilled).values()
                )
                if rule_set:
                    score.update(
                        rule_set_counts(
                            source, manufacturer=manufacturer, layers=layers, pcb=refilled
                        )
                    )
                return score
        finally:
            candidate._path, candidate._source_path = path, source_path

    return referee


def _clean_transfer_staircases(
    before: PCB,
    candidate: PCB,
    span: TransferSpan,
    *,
    source: Path,
    manufacturer: str | None,
    layers: int,
) -> list[dict[str, Any]]:
    """Repair newly exposed staircases touching a transfer end on its original layer."""
    from kicad_tools.cli.check_cmd import build_check_rule_set
    from kicad_tools.cli.runner import run_refill_zones
    from kicad_tools.core.sexp_file import save_pcb
    from kicad_tools.drc.repair_redundant_copper import RedundantCopperRepairer

    checker = build_check_rule_set(
        source, manufacturer=manufacturer, layers=layers, pcb=before
    ).checker
    rule = checker.redundant_copper_rule()
    previous = {
        tuple(f.witnesses)
        for f in rule.check(before, checker.design_rules).violations
        if f.rule_id == "redundant_copper_staircase"
    }
    with tempfile.TemporaryDirectory(prefix="kct_planecleanup_") as td:
        staged = _with_sidecars(Path(td) / source.name, source)
        save_pcb(candidate._sexp, staged)
        if not run_refill_zones(staged, require_save=True).success:
            return []
        repairer = RedundantCopperRepairer(
            staged,
            rule=rule,
            design_rules=checker.design_rules,
            allow_junction_paths=True,
            only_reported=True,
        )
        incident = {
            seg.uuid
            for seg in repairer.pcb.segments
            if seg.layer == span.layer
            and any(
                math.dist(point, via) <= 1e-6
                for point in (seg.start, seg.end)
                for via in (span.via_a, span.via_b)
            )
        }
        findings = [
            f
            for f in rule.check(repairer.pcb, checker.design_rules).violations
            if f.rule_id == "redundant_copper_staircase"
            and span.net_name in f.nets
            and f.layer == span.layer
            and incident.intersection(f.witnesses)
            and tuple(f.witnesses) not in previous
        ]
        if not findings:
            return []
        edits = repairer.plan(findings).edits
        if not edits:
            return []
        # Copy only the stock repair's touched tracks. Keeping the staged nodes
        # preserves their properties, and replacing a trim leaves the planner's
        # pre-transfer nodes intact if the full referee rejects the edit.
        touched = set().union(*(edit.uuids for edit in edits))
        candidate.remove_segments([seg for seg in candidate.segments if seg.uuid in touched])
        for node, seg in zip(repairer._seg_nodes, repairer.pcb.segments, strict=True):
            if seg.uuid in touched:
                candidate._sexp.children.append(node)
                candidate._segments.append(seg)
        candidate._invalidate_dedup_keys()
        # The repair reports sheet coordinates (as KiCad shows them); the
        # repairer's own records are board-relative.
        ox, oy = before.board_origin
        records = [edit.to_dict() for edit in edits]
        for record in records:
            for seg in record["added"]:
                seg["start"] = [round(seg["start"][0] + ox, 6), round(seg["start"][1] + oy, 6)]
                seg["end"] = [round(seg["end"][0] + ox, 6), round(seg["end"][1] + oy, 6)]
        return records


# ---------------------------------------------------------------------------
# Plotted contacts
# ---------------------------------------------------------------------------


def plotted_contacts(pcb: PCB) -> dict[tuple[str, str], list[int]]:
    """Contacts of the zone net in each plotted (filled) region of every pour.

    The committed fills are what KiCad plots, so this is the fill-faithful
    counterpart of the repair's geometric piece count: for every pour
    zone/layer the filled polygons plus the net's plotted pads, vias and
    tracks on that layer are merged into regions, and each region
    is counted for the pads and vias of the zone's net it touches.  Counts are
    sorted, largest first; an unfilled zone reports ``[]``.
    """
    from shapely.geometry import Polygon  # type: ignore[import-untyped]
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    from kicad_tools.validate.rules.plane_split import _layers_of, collect_copper_items

    out: dict[tuple[str, str], list[int]] = {}
    name_to_number = {n.name: n.number for n in pcb.nets.values() if n.name}

    def resolve(number: int, name: str) -> int:
        return name_to_number.get(name, 0) if number == 0 and name else number

    fills_by_net_layer: dict[tuple[int, str], list[Polygon]] = {}
    for zone in pcb.zones:
        if getattr(zone, "keepout", None) is not None or not zone.polygon:
            continue
        net = resolve(zone.net_number, zone.net_name)
        if net == 0:
            continue
        for layer in _layers_of(zone):
            fills_by_net_layer.setdefault((net, layer), []).extend(
                Polygon(region)
                for index, region in enumerate(zone.filled_polygons)
                if len(region) >= 3 and zone.filled_polygon_layer(index) == layer
            )
    layers = sorted({layer for _, layer in fills_by_net_layer})
    copper = collect_copper_items(pcb, layers, resolve)
    for (net, layer), fills in fills_by_net_layer.items():
        key = (pcb.nets[net].name if net in pcb.nets else f"net {net}", layer)
        if not fills:
            out[key] = []
            continue
        items = [item for item in copper.get(layer, []) if item.net_number == net]
        contacts = [item.geom for item in items if item.kind in {"pad", "via"}]
        merged = unary_union([*fills, *(item.geom for item in items)])
        regions = [g for g in getattr(merged, "geoms", [merged]) if g.geom_type == "Polygon"]
        counts = [sum(1 for contact in contacts if g.intersects(contact)) for g in regions]
        out[key] = sorted((count for count in counts if count), reverse=True)
    return out


def _contacts_text(contacts: Mapping[str, list[int]]) -> str:
    """``GND/F.Cu [41, 2, 2]`` per zone/layer, for the text report."""
    if not contacts:
        return "none"
    return "; ".join(f"{key} {counts}" for key, counts in sorted(contacts.items()))


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _transferable(args: argparse.Namespace) -> Callable[[str], bool] | None:
    include = {n for n in (getattr(args, "nets", None) or []) if n}
    exclude = {n for n in (getattr(args, "exclude_nets", None) or []) if n}
    if not include and not exclude:
        return None
    return lambda name: (not include or name in include) and name not in exclude


def run_repair_plane_split_command(args: argparse.Namespace) -> int:
    """Entry point of ``kct repair-plane-split``."""
    from kicad_tools.cli.runner import run_refill_zones
    from kicad_tools.manufacturers import get_profile
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules
    from kicad_tools.schema.pcb import PCB

    board = Path(args.pcb)
    if not board.exists():
        print(f"Error: PCB file not found: {board}", file=sys.stderr)
        return 2
    output = Path(args.output) if args.output else board
    pcb = PCB.load(board)
    layers = args.layers or max(len(pcb.copper_layers), 2)
    design_rules = None
    if args.mfr:
        try:
            design_rules = get_profile(args.mfr).get_design_rules(layers)
        except Exception:  # noqa: BLE001 - an unknown profile only costs the via-size default
            design_rules = None
    clearances = BoardClearanceRules.from_board(board)
    referee = (
        None
        if args.dry_run
        else make_referee(
            board,
            rules_from=board,
            manufacturer=args.mfr,
            layers=layers,
            rule_set=not args.no_rule_set,
        )
    )
    result = repair_plane_splits(
        pcb,
        referee=referee,
        clearances=clearances,
        design_rules=design_rules,
        max_span_mm=args.max_span_mm,
        max_transfers=args.max_transfers,
        transferable=_transferable(args),
        dry_run=args.dry_run,
        clean_staircases=partial(
            _clean_transfer_staircases, source=board, manufacturer=args.mfr, layers=layers
        ),
    )

    before_contacts: dict[tuple[str, str], list[int]] = {}
    after_contacts: dict[tuple[str, str], list[int]] = {}
    if not args.dry_run and referee is not None and result.total_splits:
        # The plotted regions of the input, refilled once in a scratch copy.
        with tempfile.TemporaryDirectory(prefix="kct_planeplot_") as td:
            probe = Path(td) / board.name
            shutil.copy2(board, probe)
            _with_sidecars(probe, board)
            if run_refill_zones(probe).success:
                before_contacts = plotted_contacts(PCB.load(probe))
    if result.changed and not args.dry_run:
        # The saved fill must match the input's project, not whatever sits
        # beside ``--output``: refill a staged copy beside the input's sidecars
        # and copy it back (the optimize-traces precedent, Issue #10121).
        with tempfile.TemporaryDirectory(prefix="kct_planesave_") as td:
            staged = _with_sidecars(Path(td) / output.name, board)
            pcb.save(staged)
            refill = run_refill_zones(staged, require_save=True)
            if refill.success:
                after_contacts = plotted_contacts(PCB.load(staged))
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(staged, output)
            else:
                result.refuse(
                    "final_refill_failed",
                    f"could not refill the output board's zones: {refill.stderr}",
                )
                after_contacts = before_contacts

    document = _document(result, output, args, before_contacts, after_contacts)
    if args.format == "json":
        print(json.dumps(document, indent=2))
    elif not args.quiet:
        _print_text(document)
    if result.refused_reason:
        return 2
    if not result.total_splits:
        return 0
    return 0 if not result.unrepaired else 2


def _document(
    result: PlaneSplitResult,
    output: Path,
    args: argparse.Namespace,
    before_contacts: Mapping[tuple[str, str], list[int]],
    after_contacts: Mapping[tuple[str, str], list[int]],
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "command": "repair-plane-split",
        "board": str(args.pcb),
        "output": str(output),
        "dry_run": bool(args.dry_run),
        "saved": bool(result.changed and not args.dry_run),
        "exit_status": 2 if (result.refused_reason or result.unrepaired) else 0,
        **result.to_dict(),
        "plotted_contacts_before": _contacts_dict(before_contacts),
        "plotted_contacts_after": _contacts_dict(after_contacts),
    }
    return document


def _contacts_dict(contacts: Mapping[tuple[str, str], list[int]]) -> dict[str, list[int]]:
    return {f"{net}/{layer}": list(counts) for (net, layer), counts in sorted(contacts.items())}


def _print_text(document: dict[str, Any]) -> None:
    out = sys.stdout
    board = document["board"]
    print(f"Plane split repair: {board}", file=out)
    if document["dry_run"]:
        print("  (dry run: nothing written)", file=out)
    if not document["total_splits"]:
        print("  No plane split found. Nothing to repair.", file=out)
    for piece in document["pieces"]:
        print(
            f"  Split: zone [{piece['zone_net']}] on {piece['layer']} -- "
            f"{piece['before']} pad-bearing piece(s), contacts {piece['contacts_before']}",
            file=out,
        )
    if document["refused_reason"]:
        print(f"  Refused: {document['refused_reason']}", file=out)
        return
    print(f"  Transfers kept: {document['repaired']}", file=out)
    for number, action in enumerate(document["actions"], start=1):
        print(f"    {number}. {action['detail']}", file=out)
    if document["unrepaired"]:
        print(f"  Left alone: {len(document['unrepaired'])}", file=out)
        for item in document["unrepaired"]:
            print(f"    zone [{item['zone_net']}] on {item['layer']}: {item['reason']}", file=out)
            if item["detail"]:
                print(f"      {item['detail']}", file=out)
    for piece in document["pieces"]:
        print(
            f"  Contacts: zone [{piece['zone_net']}] on {piece['layer']}: "
            f"{piece['before']} piece(s) {piece['contacts_before']} -> "
            f"{piece['after']} piece(s) {piece['contacts_after']}",
            file=out,
        )
    before, after = document["plotted_contacts_before"], document["plotted_contacts_after"]
    if before or after:
        print(
            f"  Plotted contacts (refilled): {_contacts_text(before)} -> {_contacts_text(after)}",
            file=out,
        )
    for label, key in (("Referee before", "referee_before"), ("Referee after", "referee_after")):
        score = document[key]
        if score is not None:
            shown = ", ".join(f"{k}={v}" for k, v in sorted(score.items()) if v) or "clean"
            print(f"  {label}: {shown}", file=out)
    if document["saved"]:
        print(f"  Saved: {document['output']} (zones refilled)", file=out)
    remaining = document["splits_remaining"]
    if remaining:
        print(f"  {remaining} split(s) remain.", file=out)
    elif document["total_splits"]:
        print("  Every split repaired.", file=out)


__all__: list[str] = [
    "add_repair_plane_split_args",
    "make_referee",
    "native_counts",
    "plotted_contacts",
    "run_repair_plane_split_command",
]
