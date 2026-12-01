"""
CLI command for trace optimization.

Usage:
    kct optimize-traces board.kicad_pcb
    kct optimize-traces board.kicad_pcb --net "NET8"
    kct optimize-traces board.kicad_pcb -o optimized.kicad_pcb
    kct optimize-traces board.kicad_pcb --drc-aware --mfr jlcpcb --layers 4

Machine output (``--format json``, issue #4674): one deterministic document
describing the run -- the resolved ``pcb``/``output`` paths, the enabled
``optimizations``, the before/after ``stats`` and whether the result was
``saved`` -- or ``{"error": ..., "success": false}`` on any failure, with the
exit code unchanged.  See ``docs/reference/machine-output.md``.
"""

import argparse
import contextlib
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kicad_tools.cli.format_options import FORMAT_JSON, add_format_flag, emit_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from shapely.geometry.base import BaseGeometry  # type: ignore[import-untyped]

    from kicad_tools.creepage.output_audit import CreepageAudit
    from kicad_tools.optim.pour_slot_cleanup import PourSlotGap


def _fail(as_json: bool, pcb: str, message: str, *, text: str | None = None, **details) -> int:
    """Report an optimize-traces failure as a document (JSON) or prose (text).

    ``text`` overrides the conventional ``Error: <message>`` prose for the one
    failure path that deliberately words itself differently (``Error during
    optimization: ...``); text-mode output stays byte-identical.
    """
    if as_json:
        emit_json(
            {
                "command": "optimize-traces",
                "pcb": pcb,
                "error": message,
                "saved": False,
                "success": False,
                **details,
            }
        )
    else:
        print(text if text is not None else f"Error: {message}", file=sys.stderr)
    return 1


@contextlib.contextmanager
def _deterministic_uuids(pcb_path: Path, net_filter: str | None = None):
    """Emit reproducible UUIDs for segments/vias the optimizer writes (Issue #8297).

    The seed is derived from the input board bytes and the ``--net`` filter, not
    a constant: a fixed seed restarts the same UUID stream on every invocation,
    so re-running on an already-optimized board with ``--net`` handed the
    filtered net UUIDs other nets still held from the first run (duplicates).
    The same input and flags still give the same output.

    The post-write kicad-cli refill (#8286) re-saves the board with items
    ordered by UUID, so random UUIDs made the written ``(segment ...)`` order
    -- and therefore the file -- differ run to run.  Seeds the global
    ``random`` module (what the router's deterministic-UUID mode consumes) and
    restores both it and the toggle afterwards.
    """
    import hashlib
    import random

    from kicad_tools.router.primitives import (
        enable_deterministic_uuids,
        is_deterministic_uuids_enabled,
    )

    prev_enabled = is_deterministic_uuids_enabled()
    prev_state = random.getstate()
    digest = hashlib.sha256(pcb_path.read_bytes())
    digest.update(b"\0net-filter\0" + (net_filter or "").encode())
    random.seed(int.from_bytes(digest.digest()[:8], "big"))
    enable_deterministic_uuids(True)
    try:
        yield
    finally:
        enable_deterministic_uuids(prev_enabled)
        random.setstate(prev_state)


def _kicad_cli_clearance_errors(pcb_path: Path, rules_from: Path | None = None) -> dict:
    """Whole-board kicad-cli clearance error count; never raises (Issue #8322).

    Counts every error whose type contains ``clearance`` (so
    ``copper_edge_clearance`` and ``hole_clearance`` are included on purpose).
    If ``rules_from`` is given, the board is checked as a temporary copy with
    ``rules_from``'s sibling ``.kicad_pro``/``.kicad_dru`` staged beside it, so
    an output written elsewhere is judged under the same rules as the input.

    The in-process ``--drc-aware`` referee ignores the board's ``.kicad_dru``,
    so this runs kicad-cli (``--refill-zones``, board not saved; the sibling
    ``.kicad_pro``/``.kicad_dru`` are read in place) as the authority.
    Returns ``{"available": bool, "clearance_errors": int | None,
    "reason": str | None}``.
    """
    import json
    import shutil
    import tempfile

    from kicad_tools.cli.runner import run_drc

    try:
        with tempfile.TemporaryDirectory(prefix="kct_optdrc_") as td:
            report = Path(td) / "drc.json"
            target = pcb_path
            if rules_from is not None:
                stage = Path(td) / "stage"
                stage.mkdir()
                target = stage / pcb_path.name
                shutil.copy2(pcb_path, target)
                for suffix in (".kicad_pro", ".kicad_dru"):
                    src = rules_from.with_suffix(suffix)
                    if src.exists():
                        shutil.copy2(src, target.with_suffix(suffix))
            result = run_drc(
                target,
                output_path=report,
                format="json",
                schematic_parity=False,
                refill_zones=True,
            )
            if not report.exists():
                reason = (result.stderr or "").strip() or "kicad-cli wrote no DRC report"
                return {"available": False, "clearance_errors": None, "reason": reason}
            data = json.loads(report.read_text())
    except Exception as e:
        return {"available": False, "clearance_errors": None, "reason": str(e)}
    count = sum(
        1
        for v in data.get("violations", [])
        if "clearance" in str(v.get("type", "")) and v.get("severity", "error") == "error"
    )
    return {"available": True, "clearance_errors": count, "reason": None}


def _make_kicad_cli_arbiter(rules_from: Path):
    """Board-text -> kicad-cli clearance error count under ``rules_from``'s rules.

    Returns ``None`` when kicad-cli cannot run (Issue #8367).
    """
    import tempfile

    def arbiter(board_text: str) -> int | None:
        with tempfile.TemporaryDirectory(prefix="kct_optarb_") as td:
            board = Path(td) / "arb.kicad_pcb"
            board.write_text(board_text)
            res = _kicad_cli_clearance_errors(board, rules_from=rules_from)
        return res["clearance_errors"] if res["available"] else None

    return arbiter


def _make_opens_verifier(rules_from: Path):
    """Board-text -> ``{net: unconnected items}`` via kicad-cli (Issue #8632).

    Includes zone/via connectivity (``--refill-zones``), which the optimizer's
    pad-to-pad guard cannot model.  Returns ``None`` when kicad-cli cannot run.
    """
    import json
    import re
    import shutil
    import tempfile
    from collections import Counter

    from kicad_tools.cli.runner import run_drc

    def verify(board_text: str) -> dict[str, int] | None:
        try:
            with tempfile.TemporaryDirectory(prefix="kct_optopen_") as td:
                stage = Path(td) / "stage"
                stage.mkdir()
                target = stage / "opens.kicad_pcb"
                target.write_text(board_text)
                for suffix in (".kicad_pro", ".kicad_dru"):
                    src = rules_from.with_suffix(suffix)
                    if src.exists():
                        shutil.copy2(src, target.with_suffix(suffix))
                report = Path(td) / "drc.json"
                run_drc(
                    target,
                    output_path=report,
                    format="json",
                    schematic_parity=False,
                    refill_zones=True,
                )
                if not report.exists():
                    return None
                data = json.loads(report.read_text())
        except Exception:
            return None
        counts: Counter[str] = Counter()
        for item in data.get("unconnected_items", []):
            nets = set()
            for it in item.get("items", []):
                nets.update(re.findall(r"\[([^\]]+)\]", str(it.get("description", ""))))
            for n in nets:
                counts[n] += 1
        return dict(counts)

    return verify


def _make_drc_verifier(rules_from: Path):
    """Board-text -> ``{rule type: count}`` via kicad-cli (Issue #8720).

    Counts every violation type (plus ``unconnected``) under the project's
    ``.kicad_pro``/``.kicad_dru``, so a rewrite that raises any rule count the
    in-process referee cannot model is rolled back.  ``None`` when kicad-cli
    cannot run.
    """
    import tempfile

    def verify(board_text: str) -> dict[str, int] | None:
        with tempfile.TemporaryDirectory(prefix="kct_optdrc_") as td:
            probe = Path(td) / "drc.kicad_pcb"
            probe.write_text(board_text)
            return _kicad_cli_drc_counts(probe, rules_from=rules_from)

    return verify


def _make_creepage_verifier(args) -> "CreepageAudit":
    """Board-text -> ``{"netA|netB|layer": shortfall units}`` for un-waived failing pairs.

    Runs the same audit as ``kct creepage`` (same voltage map, standard,
    pollution degree and material group; same-footprint and attach-zone
    waivers on) on the candidate board (Issue #8632).  Counts are per-pair
    shortfall, so a rewrite that deepens an already-failing pair is a
    regression too (Issue #9640).  ``None`` if it cannot run.
    """
    from kicad_tools.creepage.output_audit import CreepageAudit

    return CreepageAudit(
        voltage_map=args.voltage_map,
        standard=args.creepage_standard,
        pollution_degree=args.pollution_degree,
        material_group=args.material_group,
        hv_threshold=args.hv_threshold,
    )


def _kicad_cli_drc_summary(before: dict | None, after: dict | None, has_dru: bool) -> dict:
    """Combine the before/after kicad-cli runs into the reported summary (#8322)."""
    ok = (
        before is not None
        and after is not None
        and bool(before["available"] and after["available"])
    )
    summary: dict = {
        "available": ok,
        "clearance_errors_before": before["clearance_errors"] if before else None,
        "clearance_errors_after": after["clearance_errors"] if after else None,
        "regression": False,
        "dru_not_evaluated": (not ok) and has_dru,
        "reason": None,
    }
    if before is not None and after is not None and ok:
        summary["regression"] = after["clearance_errors"] > before["clearance_errors"]
    else:
        summary["reason"] = next(
            (r["reason"] for r in (before, after) if r and not r["available"]), None
        )
    return summary


def _drc_summary_suffix(stats, cli_drc: dict | None) -> str:
    """Suffix for the ``DRC errors:`` summary line (Issues #8322, #8419, #9748)."""
    delta = stats.drc_errors_after - stats.drc_errors_before
    cli_regressed = bool(cli_drc and cli_drc["regression"])
    cli_unchecked = bool(cli_drc and cli_drc["dru_not_evaluated"])
    # Issue #9748: the line may never claim bare "no regressions" while the
    # referee was blind to ``mask_to_copper``.  "screened": the conservative
    # geometric screen ran and its count is inside the totals above;
    # "not_evaluated": the pure snapshot could not model this board, so the
    # totals say nothing about mask exposure.  "off" (no cited policy for
    # this --mfr) changes nothing: ``kct check --mfr`` runs no mask check
    # for that manufacturer either.
    mask_note = {
        "screened": "incl. mask_to_copper screen",
        "not_evaluated": "mask_to_copper not evaluated",
    }.get(getattr(stats, "drc_mask_screen", "off"))
    tail = f"; {mask_note}" if mask_note else ""
    if cli_regressed:
        # Never claim "no regressions" on the in-process referee alone.
        return f"(in-process referee only; see kicad-cli line below{tail})"
    if cli_unchecked:
        return f"(DRC referee does not evaluate project .kicad_dru rules{tail})"
    if delta > 0 and cli_drc and cli_drc["available"]:
        # kicad-cli arbitrated and found no regression: the in-process delta
        # is advisory only, never "N new errors".
        return (
            f"(in-process advisory: {delta} more; kicad-cli reports no regression, "
            f"{stats.nets_rolled_back} nets rolled back{tail})"
        )
    if delta > 0:
        return f"({delta} new errors, {stats.nets_rolled_back} nets rolled back{tail})"
    if stats.nets_rolled_back > 0:
        return f"(no regressions, {stats.nets_rolled_back} nets rolled back{tail})"
    return f"(no regressions{tail})"


def _pour_slot_mask_note(pour_slots: dict) -> str:
    """Suffix for the ``Pour slots:`` line naming the mask check performed.

    Issue #10883: ``off`` (no manufacturer mask policy) says nothing, like the
    ``DRC errors:`` suffix; otherwise the line never lets a saved cleanup edit
    pass for a screened one.
    """
    status = pour_slots.get("mask_to_copper", "off")
    if status == "off":
        return ""
    gaps = pour_slots.get("mask_to_copper_gaps") or []
    if status == "partial":
        return f"; mask_to_copper: partial screen (not modeled: {', '.join(gaps)})"
    if status == "not_evaluated":
        return "; mask_to_copper: not evaluated"
    return "; mask_to_copper: screened"


def _kicad_cli_drc_counts(board: Path, rules_from: Path | None = None) -> dict[str, int] | None:
    """Per-category kicad-cli DRC counts incl. ``unconnected``; ``None`` if it cannot run.

    Like :func:`_kicad_cli_clearance_errors` (``--refill-zones``, sidecars of
    ``rules_from`` staged beside a copy) but counts every violation type, so
    the pour-slot referee notices any rule that rises (Issue #8440).
    """
    import json
    import shutil
    import tempfile
    from collections import Counter

    from kicad_tools.cli.runner import run_drc

    try:
        with tempfile.TemporaryDirectory(prefix="kct_slotdrc_") as td:
            stage = Path(td) / "stage"
            stage.mkdir()
            target = stage / board.name
            shutil.copy2(board, target)
            src_base = rules_from if rules_from is not None else board
            for suffix in (".kicad_pro", ".kicad_dru"):
                src = src_base.with_suffix(suffix)
                if src.exists():
                    shutil.copy2(src, target.with_suffix(suffix))
            report = Path(td) / "drc.json"
            run_drc(
                target, output_path=report, format="json", schematic_parity=False, refill_zones=True
            )
            if not report.exists():
                return None
            data = json.loads(report.read_text())
    except Exception:
        return None
    counts: Counter[str] = Counter(str(v.get("type", "")) for v in data.get("violations", []))
    counts["unconnected"] = len(data.get("unconnected_items", []))
    return dict(counts)


def _pour_slot_mask_count(
    mask_screen: Any, probe: Path, candidate: Any, rules: Path
) -> tuple[dict[str, int] | None, str, list[str]]:
    """``(findings, status, gaps)`` of the manufacturer mask screen for ``candidate``.

    ``findings`` maps each exposed opening to its error-class pair count, so the
    referee can reject an edit that *moves* an exposure to another opening even
    when the total is unchanged.

    ``candidate`` is the edited board already saved at ``probe`` (Issue #10883).
    The pure mask snapshot reads the project's ``.kicad_pro``/``.kicad_dru``
    beside the board, so they are staged beside the probe the way the ordinary
    referee stages them (#9748); ``rules`` is the board or ``--project`` they
    sit beside.  ``status`` is ``"screened"`` when the snapshot modeled every
    opening, ``"partial"`` when it modeled some (``gaps`` names the features it
    could not) and ``"not_evaluated"`` when it modeled none, in which case
    ``count`` is ``None`` and no ``mask_to_copper`` count may be claimed.
    """
    import shutil

    for suffix in (".kicad_pro", ".kicad_dru"):
        src = rules.with_suffix(suffix)
        if src.exists():
            shutil.copy2(src, probe.with_suffix(suffix))
    findings, gaps = mask_screen.count_modeled_by_opening(probe, candidate)
    status = "not_evaluated" if findings is None else ("partial" if gaps else "screened")
    return findings, status, list(gaps)


#: Pour fill below this (mm^2) is measurement noise, not copper (Issue #11094).
_FILL_EPS_MM2 = 1e-6


@dataclass(frozen=True)
class _PourFill:
    """Filled pour copper of a saved board: ``(layer, net, polygon)`` per fill."""

    polys: tuple[tuple[str, str, "BaseGeometry"], ...]

    def area_by_layer(self) -> dict[str, float]:
        areas: dict[str, float] = {}
        for layer, _net, poly in self.polys:
            areas[layer] = areas.get(layer, 0.0) + poly.area
        return areas

    def area_in(self, layer: str, region: "BaseGeometry", *, nets: tuple[str, ...] = ()) -> float:
        """Pour area inside ``region`` on ``layer``, from zones of any net but ``nets``."""
        return float(
            sum(
                poly.intersection(region).area
                for ly, net, poly in self.polys
                if ly == layer and net not in nets and poly.intersects(region)
            )
        )


def _read_pour_fill(board: Path) -> _PourFill | None:
    """``_PourFill`` of a saved board, or ``None`` when its fill cannot be read.

    Issue #11094: a board with pour zones but no filled polygon is one the
    refill did not reach, so a referee must not pass it as "nothing lost".
    """
    from shapely.geometry import Polygon  # type: ignore[import-untyped]

    from kicad_tools.schema.pcb import PCB

    try:
        pcb = PCB.load(str(board))
        pours = [zone for zone in pcb.zones if zone.keepout is None]
        polys = []
        for zone in pours:
            grow = zone.fill_inflation()
            for i, ring in enumerate(zone.filled_polygons):
                if len(ring) < 3:
                    continue
                poly = Polygon(ring)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if grow:
                    poly = poly.buffer(grow)
                polys.append((zone.filled_polygon_layer(i), zone.net_name, poly))
    except Exception:
        return None
    if pours and not polys:
        return None
    return _PourFill(tuple(polys))


def _pour_fill_counts(
    reference: _PourFill, after: _PourFill, gaps: "Sequence[PourSlotGap]"
) -> dict[str, int]:
    """``pour_fill`` counts of ``after`` against ``reference`` (Issue #11094).

    ``pour_fill`` is the pour area lost in whole mm^2 rounded up -- per layer,
    so a gain on one layer cannot hide a loss on another.  Each gap the edit
    meant to fill that is still empty adds ``pour_fill@<where>``: the slot
    census clearing is no evidence that the pour returned.
    """
    before_areas = reference.area_by_layer()
    after_areas = after.area_by_layer()
    lost = sum(
        max(0.0, before_areas.get(layer, 0.0) - after_areas.get(layer, 0.0))
        for layer in before_areas.keys() | after_areas.keys()
    )
    counts = {"pour_fill": math.ceil(lost - _FILL_EPS_MM2) if lost > _FILL_EPS_MM2 else 0}
    for gap in gaps:
        window = gap.window()
        if window.area <= _FILL_EPS_MM2:
            continue
        if after.area_in(gap.layer, window, nets=gap.nets) <= _FILL_EPS_MM2:
            counts[f"pour_fill@{gap.where}"] = 1
    return counts


def _make_pour_fill_referee(rules_from: Path | None):
    """``(probe, gaps) -> {pour_fill: ...}`` or ``None``: the fill half of the referee.

    Issue #11094.  ``probe`` is a saved candidate.  It is refilled through the
    path the written board takes afterwards and its pour is measured against
    the first board measured, which is ``cleanup_pour_slots``'s baseline of the
    unedited board.  ``None`` when the refill cannot run or its fill cannot be
    read back, so the caller reports the referee unavailable rather than pass.
    """
    reference: _PourFill | None = None

    def counts(probe: Path, gaps: "tuple[PourSlotGap, ...]") -> dict[str, int] | None:
        nonlocal reference
        refilled, _error = _refill_written_board(probe, rules_from=rules_from)
        if not refilled:
            return None
        fill = _read_pour_fill(probe)
        if fill is None:
            return None
        if reference is None:
            reference = fill
        return _pour_fill_counts(reference, fill, gaps)

    return counts


def _run_pour_slot_pass(
    written: Path,
    rules_from: Path | None,
    pack: bool = False,
    mask_screen: Any | None = None,
    movable_nets: set[str] | None = None,
) -> dict:
    """Run the refereed pour-slot cleanup on the written board (Issue #8440).

    Returns the :meth:`PourSlotCleanupResult.to_dict` summary plus the
    ``mask_to_copper`` check the referee performed (Issue #10883):
    ``"off"`` without a manufacturer mask policy, otherwise the screen status
    above with ``mask_to_copper_gaps`` naming what it could not model.  With a
    policy the referee's counts carry the screen, so an edit whose
    ``mask_to_copper`` count rises is reverted like any other regression -- the
    acceptance the ordinary per-net pass already applies (#9748).

    Issue #11094: every candidate is also refilled and its pour measured
    against the unedited board, so an edit that loses pour area, or whose gap
    the refilled fill does not return to, is reverted like any other
    regression and the reason names ``pour_fill``.

    The board is rewritten only when at least one edit was accepted; zones are
    refilled afterwards through the shared kicad-cli path.
    """
    import tempfile

    from kicad_tools.optim.pour_slot_cleanup import cleanup_pour_slots
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.load(str(written))
    rules = rules_from or written
    clearances = BoardClearanceRules.from_board(rules)
    mask_status = "off"
    mask_gaps: list[str] = []
    fill_counts = _make_pour_fill_referee(rules)

    def referee(candidate, *, goal: "tuple[PourSlotGap, ...]" = ()):
        nonlocal mask_status, mask_gaps
        with tempfile.TemporaryDirectory(prefix="kct_slotref_") as td:
            probe = Path(td) / written.name
            candidate.save(probe)
            score = _kicad_cli_drc_counts(probe, rules_from=rules)
            if score is None:
                return None
            score = dict(score)
            if mask_screen is not None:
                # mask_status/mask_gaps are the last candidate's, not an
                # aggregate: snapshot completeness depends on pads and project
                # settings, which no cleanup edit changes.
                findings, mask_status, mask_gaps = _pour_slot_mask_count(
                    mask_screen, probe, candidate, rules
                )
                if findings is not None:
                    score["mask_to_copper"] = score.get("mask_to_copper", 0) + sum(
                        findings.values()
                    )
                    # Per-opening keys: an edit that clears one opening and
                    # exposes another keeps the total but adds a key, so
                    # _no_worse rejects it and the reason names the opening.
                    for key, n in findings.items():
                        score[f"mask_to_copper@{key}"] = n
            # After the mask screen, which reads the candidate as saved: the
            # refill rewrites the probe's fill.
            fill = fill_counts(probe, goal)
            if fill is None:
                return None
            score.update(fill)
            return score

    result = cleanup_pour_slots(
        pcb, clearances, referee=referee, pack=pack, movable_nets=movable_nets
    )
    if mask_screen is not None and mask_status == "off":
        # Nothing was attempted (no resolvable pair, or kicad-cli could not
        # run the baseline), so the referee never screened: report what it
        # would have seen rather than a misleading "off".
        with tempfile.TemporaryDirectory(prefix="kct_slotref_") as td:
            probe = Path(td) / written.name
            pcb.save(probe)
            _found, mask_status, mask_gaps = _pour_slot_mask_count(mask_screen, probe, pcb, rules)
    summary = result.to_dict()
    summary["mask_to_copper"] = mask_status
    summary["mask_to_copper_gaps"] = mask_gaps
    if result.changed:
        pcb.save(str(written))
        _refill_written_board(written, rules_from=rules_from)
    return summary


def _refill_written_board(written: Path, rules_from: Path | None = None) -> tuple[bool, str | None]:
    """Refill zones in the written board; never raises (Issue #8286).

    With ``rules_from`` the refill runs on a scratch copy beside that project's
    ``.kicad_pro``/``.kicad_dru`` (the rules the DRC referee uses) and the
    refilled board is copied back, so the saved fill matches the selected
    project rather than whatever sits beside the board (Issue #10121).

    Returns ``(refilled, error)``; ``error`` is None on success.
    """
    import shutil
    import tempfile

    from kicad_tools.cli.runner import run_refill_zones

    try:
        if rules_from is None:
            result = run_refill_zones(written)
        else:
            with tempfile.TemporaryDirectory(prefix="kct_refill_") as td:
                stage = Path(td) / written.name
                shutil.copy2(written, stage)
                for suffix in (".kicad_pro", ".kicad_dru"):
                    src = rules_from.with_suffix(suffix)
                    if src.exists():
                        shutil.copy2(src, stage.with_suffix(suffix))
                result = run_refill_zones(stage)
                if result.success:
                    shutil.copy2(stage, written)
    except Exception as e:  # degrade like check_cmd: warn, exit code unchanged
        return False, str(e)
    if result.success:
        return True, None
    return False, result.stderr.strip() or "unknown error"


def _build_collision_checker(pcb_path: Path, project_path: Path | None = None):
    """Build a collision checker plus a grid-synced optimize function factory.

    Loads the board (existing routes included, netclass / ``.kicad_dru``
    clearances honoured by the loader) and returns ``(router, checker)``: the
    shared checker the router uses, so each optimizer rewrite is checked
    before it is accepted (Issue #8214; one clearance kernel per #5509).  The
    loader's progress lines go to stderr because ``--format json`` owns stdout.
    """
    import contextlib

    from kicad_tools.router.board_clearance_rules import BoardClearanceRules, parse_dru
    from kicad_tools.router.io import load_pcb_for_routing
    from kicad_tools.router.optimizer import make_collision_checker
    from kicad_tools.router.optimizer.collision import CollisionChecker
    from kicad_tools.router.optimizer.trace import board_rules_collision_checker

    rules_base = project_path if project_path is not None else pcb_path
    # Issue #11053: a ``.kicad_dru`` ``parse_dru`` rejects makes the
    # ``BoardRulesCollisionChecker`` refuse every rewrite, so refuse up front,
    # before the grid is built, and say why.  The reason comes from
    # ``parse_dru`` rather than ``dru_error``: the latter names only the file's
    # basename and describes route-auto's netclass fallback, which does not
    # apply here.
    board_rules = BoardClearanceRules.from_board(rules_base)
    if board_rules.dru_error is not None:
        dru_path = rules_base.with_suffix(".kicad_dru")
        _, reason = parse_dru(dru_path)
        raise ValueError(f"cannot apply {dru_path}: {reason or board_rules.dru_error}")
    with contextlib.redirect_stdout(sys.stderr):
        router, _net_map = load_pcb_for_routing(
            str(pcb_path),
            project_path=project_path,
            rules=_declared_design_rules(
                pcb_path,
                project_path=project_path,
                include_conditional_dru=False,
            ),
            router_class_floors=False,
            validate_drc=False,
            load_existing_routes=True,
            # Issue #9597: no A* here; skip the plane-zone marking cost.
            mark_plane_zones=False,
        )
    # Issue #8250: rule-area keepouts are installed lazily by the route
    # flows, never at load, so install them before the checker reads the grid.
    router._install_grid_rule_area_keepouts()
    checker: CollisionChecker = make_collision_checker(router.grid)

    # Issue #8250: a bare NPTH registers no copper, so give the checker the
    # drilled holes explicitly.  0.25 mm is KiCad's default hole_clearance.
    holes = [
        (p.x, p.y, p.drill / 2.0)
        for p in router.pads.values()
        if p.drill > 0 and not p.through_hole
    ]
    if holes:
        from kicad_tools.router.optimizer.collision import HoleClearanceChecker

        clearance = max(float(getattr(router.rules, "trace_clearance", 0.0)), 0.25)
        checker = HoleClearanceChecker(checker, holes, clearance)

    # Issue #10980: evaluate conditional ``.kicad_dru`` ``clearance`` and
    # ``physical_clearance`` rules per pair, failing closed on ``dru_error``.
    checker = board_rules_collision_checker(checker, router, board_rules)
    return router, checker


def _declared_design_rules(
    pcb_path: Path,
    project_path: Path | None = None,
    *,
    include_conditional_dru: bool = True,
):
    """The board's ``DesignRules`` with the clearance its own DRC enforces (#8269).

    ``load_pcb_for_routing`` reads clearance only from the ``.kicad_pcb``.  A
    KiCad 6+ board keeps its netclasses in the ``.kicad_pro`` (and custom rules
    in the ``.kicad_dru``), so the loader fell back to the 0.20 mm dataclass
    default: the checker then held every rewrite to 0.20 mm on a 0.1016 mm
    board, refusing moves that stay on existing copper.  The optimizer checks
    rewrites against the *requirement*, so the base is resolved with a zero
    target -- the project, DRU and ``project.kct`` fab floor, never raised by
    a router spacing preference.  The project's stricter named netclasses
    still become per-net floors in the loader (#6243); the router's own
    name-based classes do not (``router_class_floors=False``), because KiCad
    does not enforce them on a board whose files do not declare them.
    Returns ``None`` (the loader's own behaviour) when the board declares
    nothing.
    """
    from dataclasses import replace

    from kicad_tools.router.clearance_resolver import resolve_routing_clearances
    from kicad_tools.router.io import parse_pcb_design_rules

    resolved = resolve_routing_clearances(pcb_path, target_mm=0.0)
    if project_path is not None or not include_conditional_dru:
        from kicad_tools.router.clearance_resolver import (
            read_declared_clearance_rules,
            resolve_base_clearance,
            resolve_via_clearance,
        )

        declared = read_declared_clearance_rules(project_path or pcb_path)
        if not include_conditional_dru:
            declared = replace(declared, dru_conditional_mm=None)
        trace = resolve_base_clearance(
            target_mm=0.0,
            declared=declared,
            fab_floor_mm=resolved.fab_floor_mm,
            manufacturer=resolved.manufacturer,
        )
        via = resolve_via_clearance(
            declared=declared,
            fab_floor_mm=resolved.fab_floor_mm,
            manufacturer=resolved.manufacturer,
            default_mm=0.0,
            trace_clearance_mm=trace.required_mm,
        )
        trace_mm = trace.required_mm
        via_mm = via.required_mm
    else:
        trace_mm = resolved.trace.required_mm
        via_mm = resolved.via.required_mm
    if trace_mm <= 0 or via_mm <= 0:
        return None
    rules = parse_pcb_design_rules(Path(pcb_path).read_text()).to_design_rules()
    return replace(
        rules,
        trace_clearance=trace_mm,
        via_clearance=via_mm,
        grid_resolution=min(rules.grid_resolution, trace_mm / 2),
    )


def _seg_key(seg) -> tuple:
    return (seg.x1, seg.y1, seg.x2, seg.y2, seg.width, seg.layer, seg.net)


_CREEPAGE_GATE_INACTIVE_WARNING = (
    "creepage gate inactive: no --voltage-map given, so edits are not checked "
    "against pairwise creepage (pass --voltage-map to enable it)"
)


def _creepage_keys(args, stats) -> dict:
    """The creepage-gate JSON keys (Issues #8300, #8433).

    Without ``--voltage-map`` the gate is off: report that explicitly so the
    silence is not mistaken for "no creepage regressions".
    """
    if args.voltage_map is None:
        return {
            "creepage_gate": "inactive",
            "warnings": [_CREEPAGE_GATE_INACTIVE_WARNING],
        }
    audit = stats.output_checks.get("creepage")
    return {
        # Issue #8632: "active" only when the whole-board re-audit ran (or had
        # nothing to audit because no net changed).
        "creepage_gate": "active" if audit in ("ran", "unchanged") else "per_edit_only",
        "creepage_audit": audit or "not_run",
        "voltage_map": args.voltage_map,
        "creepage_skipped": [
            {"net_a": a, "net_b": b, "count": n}
            for (a, b), n in sorted(stats.creepage_skips.items())
        ],
    }


def _project_netclass_widths(
    pcb_path: Path,
    project_arg: str | None,
    net_names,
) -> dict[str, float]:
    """Resolve non-``Default`` project netclass ``track_width`` values (#10189)."""
    import json

    from kicad_tools.core.project_clearance import authored_netclass_widths

    base = Path(project_arg) if project_arg else pcb_path
    pro_path = base.with_suffix(".kicad_pro")
    if not pro_path.is_file():
        return {}
    project = json.loads(pro_path.read_text(encoding="utf-8"))
    resolved = authored_netclass_widths(project, net_names)
    return {name: nw.width for name, nw in resolved.items() if nw.width > 0}


def _make_grid_synced_optimize_fn(
    router,
    optimizer,
    project_widths: dict[str, float] | None = None,
    checker=None,
):
    """Return ``(optimize, commit)`` wrapping ``optimizer.optimize_segments``.

    * ``optimize``: net identity (Issue #8214 review) and project netclass
      ``track_width`` application (Issue #10189).  The file parser yields
      net id 0 for every segment on a KiCad-10 name-only board, while the grid
      carries the loader's dialect-normalized ids.  The optimizer excludes
      ``seg.net`` as "own net", so the segments are re-keyed to the grid id
      (looked up by net *name*) for the optimization and restored afterwards.
      When ``project_widths`` supplies a non-``Default`` class ``track_width``
      for the net (and at least one optimization pass is enabled), segments are
      updated to that width -- checking ``checker.path_is_clear`` before
      widening any segment so tight clearances / pad escapes cannot short.
      It does **not** touch the grid.
    * ``commit(net_name, original, kept)``: static grid (Issue #8214 review).
      Nets are optimized in turn, so net B must be checked against net A's
      *kept* rewrite.  ``optimize_pcb`` calls this once per net after the
      Kelvin gate has accepted or vetoed branch rewrites, so the grid follows
      the copper that is actually written, not what ``optimize`` returned.
      The old copper is unmarked and the new copper marked (the transaction
      ``apply_route_transform_grid_synced`` uses).

    ``--drc-aware`` rollback runs after the per-net loop and is not reflected
    in the grid; its DRC re-check backstops that.
    """
    from dataclasses import replace

    grid = router.grid
    base_optimize = optimizer.optimize_segments
    by_name = {r.net_name: i for i, r in enumerate(router.existing_routes) if r.net > 0}
    effective_widths = project_widths if optimizer.config.track_pass_enabled else None

    def _apply_width(items, target_w: float, exclude_net: int):
        updated = []
        for s in items:
            if abs(s.width - target_w) <= 1e-6:
                updated.append(s)
            elif (
                target_w < s.width
                or checker is None
                or checker.path_is_clear(s.x1, s.y1, s.x2, s.y2, s.layer, target_w, exclude_net)
            ):
                updated.append(replace(s, width=target_w))
            else:
                updated.append(s)
        return updated

    def optimize(segs):
        if not segs:
            return base_optimize(segs)
        net_name = segs[0].net_name
        target_w = effective_widths.get(net_name) if effective_widths else None
        idx = by_name.get(net_name)
        if idx is None:
            # Net has no copper in the grid (or neutralised ownership).
            work = _apply_width(segs, target_w, -1) if target_w is not None else segs
            out = base_optimize(work)
            return _apply_width(out, target_w, -1) if target_w is not None else out
        gid = router.existing_routes[idx].net
        work = [replace(s, net=gid) for s in segs]
        if target_w is not None:
            work = _apply_width(work, target_w, gid)
        out = base_optimize(work)
        if target_w is not None:
            out = _apply_width(out, target_w, gid)
        return [replace(s, net=segs[0].net) for s in out]

    def commit(net_name, original, kept):
        idx = by_name.get(net_name)
        if idx is None or not original:
            return
        old = router.existing_routes[idx]
        gid = old.net
        work = [replace(s, net=gid) for s in original]
        final = [replace(s, net=gid) for s in kept]
        if [_seg_key(s) for s in final] == [_seg_key(s) for s in work]:
            return
        gone = {_seg_key(s) for s in work}
        rest = [s for s in old.segments if _seg_key(s) not in gone]
        new = replace(old, segments=rest + final)
        grid.unmark_route(old)
        grid.mark_route(new)
        grid._mark_route_on_cpp_cells(new)
        grid.resync_route_occupancy([(old, new)])
        router.existing_routes[idx] = new

    return optimize, commit


#: One ounce of copper is 0.035 mm (35 um) thick.
_MM_PER_OZ = 0.035


def resolve_board_stackup_with_source(
    pcb_path: Path | str, project: Path | str | None = None
) -> tuple[int, float, dict[str, str]]:
    """Return ``(copper_layers, outer_copper_oz, sources)`` for ``pcb_path``.

    Layers come from the board's copper layer table.  Weight comes from the
    project's ``meta.copper_oz`` (written by ``kct init``), then the stackup's
    outer copper thickness, then 1.0.  Anything unreadable falls back to the
    historical ``2`` layers / ``1.0`` oz rather than failing the caller.

    ``sources`` maps ``layers`` / ``copper_oz`` to ``"board"`` when the board
    (or its project) supplied the value and ``"default (undetermined)"`` when
    the fallback was used (Issue #8639).
    """
    undetermined = "default (undetermined)"
    layers, copper_oz = 2, 1.0
    sources = {"layers": undetermined, "copper_oz": undetermined}
    pcb_path = Path(pcb_path)
    try:
        from kicad_tools.schema.pcb import PCB

        pcb = PCB.load(str(pcb_path))
        if len(pcb.copper_layers):
            layers = len(pcb.copper_layers)
            sources["layers"] = "board"
        for layer in pcb.setup.stackup if pcb.setup is not None else []:
            if layer.type == "copper" and layer.thickness > 0:
                copper_oz = round(layer.thickness / _MM_PER_OZ, 2)
                sources["copper_oz"] = "board"
                break
    except Exception:
        pass
    try:
        from kicad_tools.core.project_file import get_manufacturer_metadata, load_project

        base = Path(project) if project else pcb_path
        pro = base.with_suffix(".kicad_pro")
        if pro.exists():
            meta = get_manufacturer_metadata(load_project(pro))
            if meta.get("copper_oz"):
                copper_oz = float(meta["copper_oz"])
                sources["copper_oz"] = "board"
    except Exception:
        pass
    return layers, copper_oz, sources


def resolve_board_stackup(
    pcb_path: Path | str, project: Path | str | None = None
) -> tuple[int, float]:
    """Return ``(copper_layers, outer_copper_oz)`` for ``pcb_path`` (Issue #8633)."""
    layers, copper_oz, _ = resolve_board_stackup_with_source(pcb_path, project)
    return layers, copper_oz


def add_pour_slot_args(parser: argparse.ArgumentParser) -> None:
    """Register pour-slot cleanup options for both optimize-traces entry points."""
    parser.add_argument(
        "--pour-slots",
        action="store_true",
        help="Spread parallel different-net tracks that leave a slot in a copper pour "
        "(the kct check pour_slot advisory). Requires kicad-cli. Each edit is checked "
        "after zone refill and reverted if any DRC or unconnected count rises, if the "
        "refilled pour loses area, or if the gap the edit opened does not fill again. "
        "With --drc-aware, an edit that would expose copper through a mask opening (the "
        "manufacturer's mask_to_copper rule) is reverted too; the summary reports "
        "whether that screen ran.",
    )
    parser.add_argument(
        "--pour-slots-pack",
        action="store_true",
        help="With --pour-slots, also pack a pair when spreading it fails. Packing "
        "reduces the gap to the clearance limit and removes the ground strip "
        "between the tracks, so no fillable strip (and no pour slot) remains.",
    )


def main(argv: list[str] | None = None) -> int:
    """Main entry point for trace optimization CLI.

    With ``KCT_KICAD_DOCKER=1`` the run executes on the pinned KiCad image so the
    kicad-cli DRC baseline/after summary matches the committed evidence (#8395).
    """
    from kicad_tools.cli.kicad_toolchain import docker_fallback_enabled, run_pinned_if_docker

    if not docker_fallback_enabled():
        return _main(argv)
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("pcb", nargs="?")
    pre.add_argument("-o", "--output")
    pre.add_argument("--project")
    known, _ = pre.parse_known_args(argv)
    mounts = [Path(p).parent for p in (known.pcb, known.output, known.project) if p]
    return run_pinned_if_docker(lambda: _main(argv), mounts)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kct optimize-traces",
        description="Optimize PCB traces to minimize bends and reduce segment count",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    kct optimize-traces board.kicad_pcb
    kct optimize-traces board.kicad_pcb --net USB_D+
    kct optimize-traces board.kicad_pcb -o optimized.kicad_pcb --no-45
    kct optimize-traces board.kicad_pcb --dry-run
    kct optimize-traces board.kicad_pcb --drc-aware --mfr jlcpcb --layers 4

Shaped-on-purpose copper (Issue #9640):
    Lock a track in KiCad to mark a run as shaped on purpose (e.g. a stub held
    off a high-voltage neighbour).  optimize-traces leaves every net that owns
    a locked track completely untouched and lists it as locked_nets_skipped.
    It does not look at pads, vias, zones or footprints, and it never edits a
    locked track's net even when only some of its segments are locked.  With
    --voltage-map, unlocked nets are additionally rolled back if the rewrite
    leaves any pair further under its creepage requirement.  `kct pcb prune`
    also skips locked tracks (individually, not per net).
""",
    )

    parser.add_argument(
        "pcb",
        help="Input PCB file (.kicad_pcb)",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output PCB file (default: modify in place)",
    )
    net_group = parser.add_mutually_exclusive_group()
    net_group.add_argument(
        "--net",
        help="Only optimize the net with exactly this name (case-sensitive; "
        "'GND' does not match 'PGND'). Use --net-pattern for globs",
    )
    net_group.add_argument(
        "--net-pattern",
        metavar="GLOB",
        help="Only optimize nets whose name matches this case-sensitive glob "
        "(fnmatch), e.g. '*GND*'",
    )
    parser.add_argument(
        "--no-merge",
        action="store_true",
        help="Disable collinear segment merging",
    )
    parser.add_argument(
        "--no-zigzag",
        action="store_true",
        help="Disable zigzag elimination",
    )
    parser.add_argument(
        "--no-45",
        action="store_true",
        help="Disable 45-degree corner conversion",
    )
    parser.add_argument(
        "--no-jogs",
        action="store_true",
        help="Disable lateral jog removal (sliding short sideways steps to the next corner)",
    )
    parser.add_argument(
        "--no-staircase",
        action="store_true",
        help="Disable staircase compression",
    )
    parser.add_argument(
        "--no-pull-tight",
        action="store_true",
        help="Disable PullTight (shortening chains by sliding interior segments)",
    )
    parser.add_argument(
        "--no-detour",
        action="store_true",
        help="Disable detour shortening (replacing a chain with a shorter direct path)",
    )
    parser.add_argument(
        "--chamfer-size",
        type=float,
        default=0.5,
        help="Size of 45-degree chamfer in mm (default: 0.5)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show optimization results without writing output",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show detailed per-net statistics",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress output (for scripting)",
    )

    # DRC-aware mode arguments
    parser.add_argument(
        "--drc-aware",
        action="store_true",
        help=(
            "Enable DRC-aware mode: roll back per-net optimizations that increase violations. "
            "Gated checks: clearances, dimensions, and trace/via/pad vs foreign-net zone fill; "
            "growth in pad or short categories forces rollback, and if baseline cannot be "
            "restored all changes are reverted"
        ),
    )
    parser.add_argument(
        "--mfr",
        help="Target manufacturer for DRC rules (e.g., jlcpcb, oshpark). Required with --drc-aware",
    )
    parser.add_argument(
        "--project",
        metavar="PATH.kicad_pro",
        help="Project whose rules (.kicad_pro and sibling .kicad_dru) DRC verification "
        "uses (default: the files beside the board)",
    )
    add_pour_slot_args(parser)
    parser.add_argument(
        "--allow-default-rules",
        action="store_true",
        help="Verify against KiCad default rules when no project rules are found "
        "(otherwise that is an error)",
    )
    parser.add_argument(
        "--layers",
        type=int,
        default=None,
        help="Number of copper layers for DRC checks (default: counted from the "
        "board; 2 if it cannot be read)",
    )
    parser.add_argument(
        "--copper",
        type=float,
        default=None,
        help="Copper weight in oz for DRC checks (default: the project's "
        "meta.copper_oz, else the board stackup's outer copper, else 1.0)",
    )

    # HV creepage inputs (Issue #8300): same flags/defaults as ``kct route``.
    parser.add_argument(
        "--voltage-map",
        dest="voltage_map",
        default=None,
        metavar="FILE",
        help=(
            "JSON per-net voltage map (same format and semantics as kct route). "
            "A candidate edit that would bring a net pair below its pairwise "
            "creepage requirement is rejected on its own; other edits on the "
            "net are still applied. The whole board is then re-audited like "
            "`kct creepage`, and a net whose rewrite leaves any pair further under "
            "its requirement (a new failure, or a deeper shortfall on one that "
            "already failed, e.g. under a range map) is rolled back. The JSON "
            "lists creepage_pairs_checked and creepage_pairs_unchecked. Absent, "
            "behaviour is unchanged"
        ),
    )
    parser.add_argument(
        "--creepage-standard",
        dest="creepage_standard",
        choices=["iec60664", "iec62368"],
        default="iec60664",
        help="Creepage standard for --voltage-map (default: iec60664)",
    )
    parser.add_argument(
        "--pollution-degree",
        dest="pollution_degree",
        type=int,
        choices=[1, 2, 3],
        default=2,
        help="IEC pollution degree for --voltage-map (default: 2)",
    )
    parser.add_argument(
        "--material-group",
        dest="material_group",
        default="IIIa",
        help="Insulation material group I/II/IIIa/IIIb for --voltage-map (default: IIIa)",
    )
    parser.add_argument(
        "--hv-threshold",
        dest="hv_threshold",
        type=float,
        default=30.0,
        metavar="VOLTS",
        help="Minimum net-pair |dV| that triggers creepage widening (default: 30.0)",
    )
    add_format_flag(parser)

    args = parser.parse_args(argv)
    with contextlib.ExitStack() as files:
        return _run_optimization(args, files)


def _run_optimization(args: argparse.Namespace, files: contextlib.ExitStack) -> int:
    as_json = args.format == FORMAT_JSON

    # Validate DRC-aware arguments
    if args.drc_aware and not args.mfr:
        return _fail(
            as_json,
            args.pcb,
            "--drc-aware requires --mfr to specify the manufacturer profile (e.g., --mfr jlcpcb)",
        )

    # Issue #8369: the kicad-cli referee must run under project rules, not defaults.
    if args.drc_aware and not args.dry_run:
        from kicad_tools.sidecars import MissingProjectRulesError, resolve_project_rules

        try:
            resolve_project_rules(args.pcb, args.project, allow_default=args.allow_default_rules)
        except MissingProjectRulesError as e:
            return _fail(as_json, args.pcb, str(e))

    # Check input file exists
    pcb_path = Path(args.pcb)
    if not pcb_path.exists():
        return _fail(as_json, str(pcb_path), f"PCB file not found: {pcb_path}")

    # Issue #8633: unset --layers/--copper come from the board, not a 2-layer
    # 1 oz default.  Explicit flags still win.
    # Issue #8632: record where each value came from for the report.
    args._stack_source = {
        "layers": "flag" if args.layers is not None else "board",
        "copper_oz": "flag" if args.copper is not None else "board",
    }
    if args.layers is None or args.copper is None:
        board_layers, board_copper, board_sources = resolve_board_stackup_with_source(
            pcb_path, args.project
        )
        if args.layers is None:
            args.layers = board_layers
            args._stack_source["layers"] = board_sources["layers"]
        if args.copper is None:
            args.copper = board_copper
            args._stack_source["copper_oz"] = board_sources["copper_oz"]

    # Validate manufacturer ID if provided
    if args.mfr:
        from kicad_tools.manufacturers import get_manufacturer_ids

        valid_ids = get_manufacturer_ids()
        if args.mfr not in valid_ids:
            return _fail(
                as_json,
                str(pcb_path),
                f"Unknown manufacturer '{args.mfr}'. Valid options: {', '.join(valid_ids)}",
            )

    # Issue #8300: validate --voltage-map before any board work, with the same
    # messages and exit code as ``kct route``.  Its errors go to stderr as
    # prose; JSON mode additionally owns stdout, so report a document there.
    if args.voltage_map is not None:
        import contextlib
        import io

        from kicad_tools.cli.route_cmd import _preload_voltage_map

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = _preload_voltage_map(args)
        if rc != 0:
            msg = err.getvalue().strip()
            if as_json:
                return _fail(True, str(pcb_path), msg.removeprefix("Error: "))
            print(msg, file=sys.stderr)
            return rc
        if err.getvalue():  # warnings (e.g. unmapped pair-bound nets)
            print(err.getvalue(), end="", file=sys.stderr)
    else:
        args._pairwise_voltages = None
        args._pairwise_required = None
        # Mirror every stash attr ``_preload_voltage_map`` resets (#9685), so
        # a namespace that skipped the preload can never carry a stale edge
        # requirement from an earlier call.
        args._pairwise_intervals = None
        args._pairwise_pair_bounds = None
        args._pairwise_edge_voltage = None
        args._pairwise_edge_required = None
        # Issue #8433: the gate is silently off without a map; say so on
        # stderr (stdout may carry the table or the JSON document).
        if not args.quiet and not as_json:
            print(f"Warning: {_CREEPAGE_GATE_INACTIVE_WARNING}", file=sys.stderr)

    # Import here to avoid circular imports
    from kicad_tools.cli.progress import spinner
    from kicad_tools.router.optimizer import (
        OptimizationConfig,
        TraceOptimizer,
    )

    # JSON mode owns stdout: the banner, the spinner and the results table are
    # all suppressed so exactly one document is printed.
    quiet = args.quiet or as_json

    # Configure optimizer
    config = OptimizationConfig(
        merge_collinear=not args.no_merge,
        eliminate_zigzags=not args.no_zigzag,
        convert_45_corners=not args.no_45,
        remove_jogs=not args.no_jogs,
        compress_staircase=not args.no_staircase,
        pull_tight=not args.no_pull_tight,
        shorten_detours=not args.no_detour,
        corner_chamfer_size=args.chamfer_size,
        drc_aware=args.drc_aware,
        drc_manufacturer=args.mfr,
        drc_layers=args.layers,
        drc_copper_oz=args.copper,
    )

    # Issue #8367: the in-process referee must use the clearance the board's
    # own DRC enforces, not just the --mfr preset.
    if args.drc_aware:
        declared = _declared_design_rules(pcb_path)
        if declared is not None:
            config.drc_clearance_mm = declared.trace_clearance
        # Issue #8367: with a project ``.kicad_dru`` the in-process referee is
        # blind to its pad exemptions; let kicad-cli arbitrate when the
        # in-process count rejects every changed net.
        rules_base = Path(args.project) if args.project else pcb_path
        config.drc_project_path = rules_base
        if rules_base.with_suffix(".kicad_dru").exists():
            config.drc_arbiter = _make_kicad_cli_arbiter(rules_base)

    # Issue #8632: whole-board output verification (opens incl. zones/vias, and
    # creepage), so the "clean" report cannot hide a regression the per-net
    # guards missed.
    if args.drc_aware:
        verifier_rules = Path(args.project) if args.project else pcb_path
        config.output_verifiers["opens"] = _make_opens_verifier(verifier_rules)
        # Issue #8720: any kicad-cli rule count rising (project .kicad_dru
        # included) rolls the offending nets back.
        config.output_verifiers["drc"] = _make_drc_verifier(verifier_rules)
    creepage_audit = None
    if args.voltage_map is not None:
        creepage_audit = _make_creepage_verifier(args)
        config.output_verifiers["creepage"] = creepage_audit

    # Issue #8214: collision-check every rewrite against the board's own
    # copper instead of relying on whole-net ``--drc-aware`` rollback.  A grid
    # that cannot be built is reported, never silently downgraded to unchecked
    # rewrites.
    try:
        from kicad_tools.router.optimizer.pcb import parse_segments as _parse_opt_segments

        router, checker = _build_collision_checker(
            pcb_path,
            **(
                {"project_path": Path(args.project).with_suffix(".kicad_pro")}
                if args.project
                else {}
            ),
        )
        _segment_nets = set(_parse_opt_segments(pcb_path.read_text(encoding="utf-8")).keys())
        project_widths = _project_netclass_widths(
            pcb_path,
            args.project,
            sorted(_segment_nets | set(router.net_names.values())),
        )
    except Exception as e:
        return _fail(
            as_json,
            str(pcb_path),
            f"cannot build collision checker for {pcb_path}: {e}",
        )

    # Issue #8300: AND the --voltage-map pairwise requirement onto the checker
    # so each candidate edit is vetted individually.  Dormant (checker
    # untouched) without a voltage map or when it widens no pair.
    pairwise_checker = None
    if args.voltage_map is not None:
        from kicad_tools.cli.route_cmd import _apply_pairwise_clearance
        from kicad_tools.router.optimizer.collision import PairwiseCollisionChecker
        from kicad_tools.router.pairwise_clearance import PairwisePathChecker

        _apply_pairwise_clearance(router, args, quiet=True)
        if not args.quiet:
            # Pairs below --hv-threshold keep the DRU floor here, as in
            # ``kct route``; name them on stderr (stdout may be a JSON doc).
            from kicad_tools.cli.route_cmd import _warn_subthreshold_coverage_gap

            with contextlib.redirect_stdout(sys.stderr):
                _warn_subthreshold_coverage_gap(
                    args, args._pairwise_voltages, float(router.rules.trace_clearance)
                )
        path_checker = PairwisePathChecker.from_router(router)
        if path_checker is not None:
            # Moved traces must also clear foreign PAD copper (the #4507
            # audit's trace-vs-pad walk, same attach-zone exemption).  Pads
            # that are unreadable fail closed: a pad-blind check would pass
            # the edits the audit then flags.
            import dataclasses

            from kicad_tools.cli.route_cmd import (
                _pairwise_pad_geometry,
                _pairwise_pad_geometry_reason,
            )
            from kicad_tools.router.pairwise_clearance import normalize_net_key

            pads = _pairwise_pad_geometry(router)
            if pads is None:
                return _fail(
                    as_json,
                    str(pcb_path),
                    "--voltage-map: cannot check edits against pad copper: "
                    + (_pairwise_pad_geometry_reason(router) or "pad geometry unavailable"),
                )
            hv_nets = {n for pair in path_checker.table.required_by_pair for n in pair}
            pads = tuple(p for p in pads if normalize_net_key(p.net_name) in hv_nets)
            path_checker = dataclasses.replace(path_checker, foreign_pads=pads)
            pairwise_checker = PairwiseCollisionChecker(checker, path_checker)
            checker = pairwise_checker

    # Issue #8217: the detour pass needs every same-net pad/via of the loaded
    # board (the checker ignores same-net copper); length-matched nets are
    # left out of the map and so skipped.
    from kicad_tools.cli.route_cmd import _detour_net_anchors
    from kicad_tools.router.optimizer.kelvin_gate import KelvinBoardGate

    net_anchors = _detour_net_anchors(router, routes=router.existing_routes)
    # Kelvin nets are skipped like length-matched ones (#8217 AC2): the Kelvin
    # gate vets branch rewrites, but a whole-chain replacement is not its job.
    kelvin = KelvinBoardGate.from_pcb_text(pcb_path.read_text())
    if kelvin is not None:
        kelvin_names = {name for name, nid in kelvin.net_ids.items() if nid in kelvin.gate.kelvin}
        for net_id in [n for n in net_anchors if router.net_names.get(n) in kelvin_names]:
            del net_anchors[net_id]

    optimizer = TraceOptimizer(
        config,
        collision_checker=checker,
        net_anchors=net_anchors,
    )
    # Issue #8250: vias and pads are attachments the 45° pass must not leave
    # dangling, and the pad groups a rewrite must keep joined.
    from kicad_tools.router.optimizer.pcb import parse_vias
    from kicad_tools.router.primitives import pad_half_extents

    pad_anchors: dict[str, list] = {}
    for pad in router.pads.values():
        if pad.net > 0 and pad.net_name and not pad.steiner_point:
            layers = () if pad.through_hole else (pad.layer,)
            # Issue #8419: carry the pad copper extent so a track ending at the
            # pad edge still counts as attached in the connectivity guard.
            half_w, half_h = pad_half_extents(pad)
            pad_anchors.setdefault(pad.net_name, []).append((pad.x, pad.y, layers, half_w, half_h))
    attachments: dict[str, list[tuple[float, float]]] = {
        name: [(p[0], p[1]) for p in pts] for name, pts in pad_anchors.items()
    }
    for name, vias in parse_vias(pcb_path.read_text()).items():
        attachments.setdefault(name, []).extend((v.x, v.y) for v in vias)
    optimizer.set_pad_points(
        {name: [(p[0], p[1]) for p in pts] for name, pts in pad_anchors.items()}
    )
    optimizer.set_attachment_points(attachments)

    # Issue #9524: a rewrite may not break a pad's mask-clean escape (drop a
    # terminating end inside a same-net opening, or carry a bend/crossing into
    # any pad's opening).  Zones come from the schema parse, whose coordinates
    # are board-relative; the segment text this optimizer edits is
    # sheet-absolute, so add the board origin back.
    import dataclasses

    from kicad_tools.router.optimizer.geometry import pad_mask_zones_from_pcb
    from kicad_tools.schema.pcb import PCB as ZonePCB

    zone_pcb = ZonePCB.load(str(pcb_path))
    origin_x, origin_y = getattr(zone_pcb, "_board_origin", (0.0, 0.0))
    # Issue #9748: with a manufacturer mask policy (jlcpcb), a rewrite may
    # not carry new copper into the mask-clearance band around an opening
    # either -- the same policy floor ``kct check --mfr`` enforces.
    from kicad_tools.validate.mask_copper import default_request_for_manufacturer

    # Only ``--drc-aware`` runs with a manufacturer are in scope; every other
    # mode keeps the pre-#9748 guard (``None``).
    mask_clearance: float | None = None
    if args.drc_aware and args.mfr:
        mask_request = default_request_for_manufacturer(args.mfr)
        if mask_request is not None and mask_request.policy is not None:
            mask_clearance = mask_request.policy.clearance_mm
    optimizer.set_pad_zones(
        [
            dataclasses.replace(zone, x=zone.x + origin_x, y=zone.y + origin_y)
            for zone in pad_mask_zones_from_pcb(zone_pcb)
        ],
        danger_clearance=mask_clearance,
    )

    if project_widths and config.track_pass_enabled and zone_pcb.arcs:
        from kicad_tools.router.optimizer.arc_widths import project_arc_width_edits

        def plan_arc_widths(board_text, locked_nets):
            return project_arc_width_edits(
                board_text,
                router,
                checker,
                project_widths,
                net_filter=args.net,
                net_pattern=args.net_pattern,
                protected_nets=locked_nets | kelvin_names if kelvin is not None else locked_nets,
            )

        config.plan_arc_widths = plan_arc_widths

    # ``optimize_pcb`` calls ``self.optimize_segments`` per net; route that
    # through the grid-synced wrapper (see its docstring).  optimize_pcb has no
    # optimize_fn hook, so the instance method is deliberately rebound.
    optimizer.optimize_segments, commit_net = _make_grid_synced_optimize_fn(  # type: ignore[method-assign]
        router, optimizer, project_widths=project_widths, checker=checker
    )

    if not quiet:
        print("=" * 50)
        print("Trace Optimization")
        print("=" * 50)
        print(f"\nInput:  {pcb_path}")
        if args.output:
            print(f"Output: {args.output}")
        if args.net:
            print(f"Filter: net named '{args.net}'")
        if args.net_pattern:
            print(f"Filter: nets matching pattern '{args.net_pattern}'")
        if args.drc_aware:
            print(f"DRC:    aware (mfr={args.mfr}, layers={args.layers})")
        print()

        # Show enabled optimizations
        print("Optimizations enabled:")
        print(f"  - Collinear merge: {'yes' if config.merge_collinear else 'no'}")
        print(f"  - Zigzag elimination: {'yes' if config.eliminate_zigzags else 'no'}")
        print(f"  - 45 corners: {'yes' if config.convert_45_corners else 'no'}")
        if config.convert_45_corners:
            print(f"    (chamfer size: {config.corner_chamfer_size}mm)")
        print(f"  - Lateral jog removal: {'yes' if config.remove_jogs else 'no'}")
        print(f"  - Staircase compression: {'yes' if config.compress_staircase else 'no'}")
        print(f"  - PullTight: {'yes' if config.pull_tight else 'no'}")
        print(f"  - Detour shortening: {'yes' if config.shorten_detours else 'no'}")
        if args.drc_aware:
            print(f"  - DRC-aware rollback: yes (mfr={args.mfr})")
        print()

    # Issue #8322: kicad-cli baseline on the input, before it can be overwritten.
    cli_before: dict | None = None
    has_dru = pcb_path.with_suffix(".kicad_dru").exists()
    if args.drc_aware and not args.dry_run:
        cli_before = _kicad_cli_clearance_errors(
            pcb_path, **({"rules_from": Path(args.project)} if args.project else {})
        )

    destination = Path(args.output or pcb_path)
    candidate = destination
    input_bytes = None
    # Run post-processing on scratch copper. An exception or unavailable census
    # can then leave both an in-place input and an existing -o file untouched.
    try:
        if creepage_audit is not None:
            from kicad_tools.creepage.output_audit import staged_board

            input_bytes = pcb_path.read_bytes()
            if not args.dry_run:
                candidate = files.enter_context(staged_board(pcb_path, destination))
        with spinner("Optimizing traces...", quiet=quiet), _deterministic_uuids(pcb_path, args.net):
            stats = optimizer.optimize_pcb(
                str(pcb_path),
                output_path=str(candidate) if candidate != destination else args.output,
                net_filter=args.net,
                net_pattern=args.net_pattern,
                dry_run=args.dry_run,
                on_net_optimized=commit_net,
                net_anchors_by_name=pad_anchors,
            )
    except Exception as e:
        return _fail(
            as_json,
            str(pcb_path),
            f"during optimization: {e}",
            text=f"Error during optimization: {e}",
        )

    if args.output and not args.dry_run and candidate == destination:
        # Issue #8366: the written board keeps the input's project rules.
        from kicad_tools.sidecars import copy_project_sidecars

        copy_project_sidecars(pcb_path, Path(args.output))

    if pairwise_checker is not None:
        stats.creepage_skips = dict(pairwise_checker.skips)

    # Issue #8286: the rewrite moved copper but the board still carries the
    # zone fills it was read with; ``kct check`` reads stored fills, so refill
    # once, after the final write, through the shared kicad-cli path.
    zones_refilled: bool | None = None
    refill_error: str | None = None
    if not args.dry_run:
        zones_refilled, refill_error = _refill_written_board(
            candidate, rules_from=Path(args.project) if args.project else None
        )
        # --quiet suppresses progress, not a warning that the written file is
        # inconsistent; JSON mode reports it via ``zones_refilled`` instead.
        if zones_refilled is False and not as_json:
            print(
                "WARNING: zones were NOT refilled "
                f"({refill_error}); the written board carries stale zone fills "
                "and `kct check` may report phantom clearance_segment_zone "
                "errors.  Fix with: kct check --refill-zones, or "
                "kicad-cli pcb drc --refill-zones --save-board <pcb> "
                "(issue #8286).",
                file=sys.stderr,
            )

    pour_slots: dict | None = None
    if args.pour_slots and not args.dry_run:
        # Issue #10883: the final cleanup moves copper after the per-net pass,
        # so it keeps the same manufacturer mask screen that pass's referee
        # uses (#9748): an edit that exposes copper is reverted, not saved.
        mask_screen = None
        if args.drc_aware and args.mfr:
            from kicad_tools.router.optimizer.mask_screen import (
                mask_exposure_screen_for_manufacturer,
            )

            mask_screen = mask_exposure_screen_for_manufacturer(args.mfr)
        try:
            pour_slots = _run_pour_slot_pass(
                candidate,
                Path(args.project) if args.project else None,
                pack=args.pour_slots_pack,
                mask_screen=mask_screen,
                movable_nets={row.net for row in stats.per_net}
                if args.net or args.net_pattern
                else None,
            )
        except Exception as exc:
            if candidate == destination:
                raise
            return _fail(
                as_json,
                str(pcb_path),
                f"cannot finish candidate for creepage census: {exc}",
                creepage_gate="active",
                creepage_audit="unavailable",
                written_to=None,
            )

    # Issue #9640: gate the file the caller actually receives -- after the zone
    # refill (#8286) and the optional pour-slot pass, both of which move
    # zone copper the pre-refill census cannot see.  Name the pairs scored
    # (margins before/after) and the voltage-map pairs it could not.  When the
    # finished board leaves any pair further under its requirement than the
    # input, the optimization is discarded and the input is kept verbatim.
    creepage_report: dict = {}
    creepage_reverted = False
    if creepage_audit is not None and input_bytes is not None:
        import io

        from kicad_tools.creepage.output_audit import audit_summary, publish_board, worse_pairs
        from kicad_tools.sidecars import copy_project_sidecars

        # Match read_text() newline handling used by the per-net census, but
        # retain the exact original bytes for a measured rollback.
        creepage_input_text = io.StringIO(input_bytes.decode(), newline=None).read()

        def fail_census(reason: str) -> int:
            return _fail(
                as_json,
                str(pcb_path),
                f"{reason}; no board was written. Run kct creepage to diagnose.",
                creepage_gate="active",
                creepage_audit="unavailable",
                written_to=None,
            )

        if args.dry_run:
            if (
                stats.output_checks.get("creepage") == "unavailable"
                or creepage_audit(creepage_input_text) is None
            ):
                return fail_census("Creepage census unavailable")
        else:
            try:
                final_text = candidate.read_text()
            except (OSError, UnicodeError) as exc:
                return fail_census(f"Cannot read final board for creepage census: {exc}")
            excess = worse_pairs(creepage_audit, creepage_input_text, final_text)
            if "unverifiable" in excess:
                return fail_census("Final creepage census unavailable")
            if excess:
                creepage_reverted = True
                stats.output_verify_rolled_back["creepage_final"] = sorted(excess)
                stats.revert_to_input()
                final_text = creepage_input_text
                zones_refilled, refill_error, pour_slots = None, None, None
                print(
                    "WARNING: the finished board left creepage pairs further under their "
                    "requirement; discarded the optimization and kept the input unchanged",
                    file=sys.stderr,
                )
            creepage_report = audit_summary(
                creepage_audit, creepage_input_text, final_text, creepage_audit.required_pairs()
            )
            if creepage_report["creepage_pairs_checked"] is None:
                return fail_census("Final creepage census unavailable")
            creepage_report.update(
                creepage_gate="active",
                creepage_audit="ran",
                creepage_final_reverted_to_input=creepage_reverted,
            )
            try:
                if not creepage_reverted or pcb_path.resolve() != destination.resolve():
                    if creepage_reverted:
                        candidate.write_bytes(input_bytes)
                    copy_project_sidecars(pcb_path, destination)
                    publish_board(candidate, destination)
            except OSError as exc:
                return _fail(as_json, str(pcb_path), f"cannot publish verified board: {exc}")

    cli_drc: dict | None = None
    if args.drc_aware and not args.dry_run:
        out_path = Path(args.output or pcb_path)
        # Project/rule files are found beside the board; stage the input's
        # next to a copy of the output so both runs use the same rule set.
        same_board = out_path.resolve() == pcb_path.resolve()
        cli_after = _kicad_cli_clearance_errors(
            out_path,
            rules_from=Path(args.project) if args.project else (None if same_board else pcb_path),
        )
        cli_drc = _kicad_cli_drc_summary(cli_before, cli_after, has_dru)
    exit_code = 2 if cli_drc and cli_drc["regression"] else 0

    saved = not args.dry_run and not (
        creepage_reverted and pcb_path.resolve() == destination.resolve()
    )
    if as_json:
        emit_json(
            {
                "command": "optimize-traces",
                "pcb": str(pcb_path),
                "output": args.output,
                "net_filter": args.net,
                "net_pattern": args.net_pattern,
                "optimizations": {
                    "merge_collinear": config.merge_collinear,
                    "eliminate_zigzags": config.eliminate_zigzags,
                    "convert_45_corners": config.convert_45_corners,
                    "remove_jogs": config.remove_jogs,
                    "compress_staircase": config.compress_staircase,
                    "pull_tight": config.pull_tight,
                    "shorten_detours": config.shorten_detours,
                    "chamfer_size_mm": config.corner_chamfer_size,
                },
                "drc_aware": args.drc_aware,
                "manufacturer": args.mfr,
                "layers": args.layers,
                "copper_oz": args.copper,
                "stack_source": getattr(args, "_stack_source", {}),
                "output_checks": stats.output_checks,
                "locked_nets_skipped": stats.locked_nets_skipped,
                "output_verify_rolled_back": stats.output_verify_rolled_back,
                "stats": {
                    "nets_optimized": stats.nets_optimized,
                    "nets_rolled_back": stats.nets_rolled_back,
                    "nets_attempted": stats.nets_optimized,
                    "nets_kept": stats.nets_kept,
                    "duplicates_removed": stats.duplicates_removed,
                    "nets_connectivity_discarded": stats.nets_connectivity_discarded,
                    "connectivity_discarded_nets": stats.connectivity_discarded_nets,
                    "nets_connectivity_partial": stats.nets_connectivity_partial,
                    "connectivity_partial_nets": stats.connectivity_partial_nets,
                    "drc_failsafe_reverted": stats.drc_failsafe_reverted,
                    "drc_failsafe_rules": stats.drc_failsafe_rules,
                    "segments_before": stats.segments_before,
                    "segments_after": stats.segments_after,
                    "segment_reduction_pct": stats.segment_reduction,
                    "corners_before": stats.corners_before,
                    "corners_after": stats.corners_after,
                    "length_before_mm": stats.length_before,
                    "length_after_mm": stats.length_after,
                    "length_reduction_pct": stats.length_reduction,
                    "drc_errors_before": stats.drc_errors_before,
                    "drc_errors_after": stats.drc_errors_after,
                    "drc_mask_screen": stats.drc_mask_screen,
                    "nets_touched": [n.net for n in stats.per_net if n.changed],
                    "per_net": [
                        {
                            "net": n.net,
                            "segments_before": n.segments_before,
                            "segments_after": n.segments_after,
                            "length_before_mm": n.length_before,
                            "length_after_mm": n.length_after,
                            "rolled_back": n.rolled_back,
                            "changed": n.changed,
                            "new_violations": n.new_violations,
                        }
                        for n in stats.per_net
                    ],
                },
                "dry_run": args.dry_run,
                "saved": saved,
                "written_to": str(destination) if saved else None,
                "zones_refilled": zones_refilled,
                "zones_refill_error": refill_error,
                "kicad_cli_drc": cli_drc,
                "pour_slots": pour_slots,
                "success": exit_code == 0,
                # Issues #8300/#8433: creepage_gate always; the rest only with --voltage-map.
                **_creepage_keys(args, stats),
                **creepage_report,
            }
        )
        return exit_code

    if not quiet:
        # Display results
        print("-" * 50)
        print("Results:")
        print("-" * 50)

        # Show DRC-aware net stats
        if args.drc_aware:
            print(
                f"  Nets attempted:  {stats.nets_optimized} "
                f"(kept: {stats.nets_kept}, rolled back: {stats.nets_rolled_back})"
            )
        else:
            print(f"  Nets optimized:  {stats.nets_optimized}")
        if stats.nets_connectivity_discarded:
            print(
                f"  Discarded (would disconnect pads): {stats.nets_connectivity_discarded} "
                f"({', '.join(stats.connectivity_discarded_nets[:5])}"
                f"{', ...' if stats.nets_connectivity_discarded > 5 else ''})"
            )
        if stats.nets_connectivity_partial:
            print(
                f"  Partly kept (unsafe edits dropped): {stats.nets_connectivity_partial} "
                f"({', '.join(stats.connectivity_partial_nets[:5])}"
                f"{', ...' if stats.nets_connectivity_partial > 5 else ''})"
            )
        print()

        print(
            f"  Segments:        {stats.segments_before:>6} -> {stats.segments_after:>6}  "
            f"({-stats.segment_reduction:+.1f}%)"
        )
        print(f"  Corners:         {stats.corners_before:>6} -> {stats.corners_after:>6}")
        print(f"  Duplicates removed: {stats.duplicates_removed}")
        print(
            f"  Total length:    {stats.length_before:>6.1f}mm -> {stats.length_after:>6.1f}mm  "
            f"({-stats.length_reduction:+.1f}%)"
        )

        if args.drc_aware:
            suffix = _drc_summary_suffix(stats, cli_drc)
            print(
                f"  DRC errors:      {stats.drc_errors_before:>6} -> "
                f"{stats.drc_errors_after:>6}  {suffix}"
            )
            if stats.drc_failsafe_reverted:
                print(
                    "  WARNING: per-net rollback could not restore the DRC baseline; "
                    "all changed nets were reverted"
                )
                if stats.drc_failsafe_rules:
                    rules = ", ".join(
                        f"{r} (+{c})" for r, c in sorted(stats.drc_failsafe_rules.items())
                    )
                    print(f"           rules above baseline: {rules}")
            if cli_drc and cli_drc["available"]:
                b = cli_drc["clearance_errors_before"]
                a = cli_drc["clearance_errors_after"]
                print(f"  kicad-cli clearance errors: {b:>6} -> {a:>6}")
                if cli_drc["regression"]:
                    print(
                        f"  REGRESSION: kicad-cli reports {a - b} new clearance "
                        "error(s) on the written board (project rules incl. "
                        ".kicad_dru); the in-process referee did not see them"
                    )
            elif cli_drc:
                why = f" ({cli_drc['reason']})" if cli_drc["reason"] else ""
                print(f"  kicad-cli clearance cross-check unavailable{why}")
        if stats.locked_nets_skipped:
            shown = ", ".join(stats.locked_nets_skipped[:5])
            more = ", ..." if len(stats.locked_nets_skipped) > 5 else ""
            print(
                f"  Left untouched (locked track): {len(stats.locked_nets_skipped)} ({shown}{more})"
            )
        if args.voltage_map is not None:
            total = sum(stats.creepage_skips.values())
            print(f"  Edits skipped for creepage: {total}")
            for (a, b), count in sorted(stats.creepage_skips.items()):
                print(f"    {a} / {b}: {count}")
        print()

        touched = [n.net for n in stats.per_net if n.changed]
        if not stats.per_net:
            print(
                "Nets touched: none (no net matched the filter)"
                if (args.net or args.net_pattern)
                else "Nets touched: none"
            )
        elif touched:
            print(f"Nets touched ({len(touched)}): {', '.join(touched)}")
        else:
            print("Nets touched: none")
        print()

        if args.verbose and stats.per_net:
            print("Per-net statistics:")
            width = max(len(n.net) for n in stats.per_net)
            for n in stats.per_net:
                note = "  (rolled back)" if n.rolled_back else ""
                if n.new_violations:
                    rules = ", ".join(f"{r}={c}" for r, c in sorted(n.new_violations.items()))
                    note += f"  [new violations: {rules}]"
                print(
                    f"  {n.net:<{width}}  segments {n.segments_before:>4} -> "
                    f"{n.segments_after:>4}  length {n.length_before:>7.2f}mm -> "
                    f"{n.length_after:>7.2f}mm{note}"
                )
            print()

        if args.dry_run:
            print("(Dry run - no changes written)")
        elif not saved:
            print(f"Kept input: {pcb_path}")
        elif args.output:
            print(f"Saved to: {args.output}")
        else:
            print(f"Updated: {pcb_path}")

        if pour_slots is not None:
            if pour_slots["refused_reason"]:
                print(f"Pour slots: not cleaned ({pour_slots['refused_reason']})")
            else:
                rerouted = pour_slots.get("rerouted", 0)
                print(
                    f"Pour slots: {pour_slots['spread']} spread, {pour_slots['packed']} packed, "
                    + (f"{rerouted} rerouted, " if rerouted else "")
                    + f"{pour_slots['left_alone']} left alone "
                    f"({pour_slots['pairs_before']} -> {pour_slots['pairs_after']} slot pairs)"
                    f"{_pour_slot_mask_note(pour_slots)}"
                )
                for report in pour_slots.get("reroute_reports", []):
                    print(f"  rerouted: {report}")
                for why, count in sorted(pour_slots.get("left_alone_by_reason", {}).items()):
                    print(f"  left alone: {count} x {why}")
        elif args.pour_slots and args.dry_run:
            print("Pour slots: skipped (dry run)")

        if zones_refilled:
            print("Zones refilled via kicad-cli")
        elif zones_refilled is False:
            print("Zones NOT refilled (stale fill; see warning above)")

        print("=" * 50)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
