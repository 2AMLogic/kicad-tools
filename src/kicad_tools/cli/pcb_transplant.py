"""``kct pcb transplant SRC DST --nets A,B -o OUT`` (issue #8311).

Copies the tracks and vias of the named nets from SRC onto DST (same
placement, different routing) and writes ``OUT``.  DST is never modified.
Logic lives in :mod:`kicad_tools.pcb.transplant`; this is the glue: spec
resolution, ``--dry-run`` (rendered as a ``pcb diff``) and the optional DRC.

``--circuit spec.json`` (issue #11166) selects the bounded-circuit mode
instead of ``--nets``: each selection in the spec names the footprints it
hangs off, a SRC->DST net map and a boundary rectangle, and only the copper
inside it is moved.  The run lists clipped tracks, left-open ends, endpoint
mismatches and clearance conflicts; a conflict refuses the write unless
``--force`` is given.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from kicad_tools.cli.check_diff import DiffSideError, resolve_side

if TYPE_CHECKING:
    from kicad_tools.pcb.transplant import CircuitSelection, CircuitTransplantResult
    from kicad_tools.schema.pcb import PCB

__all__ = ["run_pcb_transplant"]


def _split_nets(nets: Sequence[str]) -> list[str]:
    """Flatten ``--nets A,B`` (and repeats) to names; commas split names."""
    out: list[str] = []
    for chunk in nets:
        out.extend(n.strip() for n in chunk.split(",") if n.strip())
    return list(dict.fromkeys(out))


def _run_drc(out: Path, *, quiet: bool = False) -> dict | None:
    """Run kicad-cli DRC; returns ``{"violations": n, "unconnected": u}`` or None."""
    from kicad_tools.cli.runner import find_kicad_cli, run_drc

    if find_kicad_cli() is None:
        print("[DRC] skipped: kicad-cli not found", file=sys.stderr)
        return None
    with tempfile.TemporaryDirectory(prefix="kct-transplant-drc-") as tmp:
        report = Path(tmp) / "drc.json"
        res = run_drc(out, output_path=report, schematic_parity=False)
        if not res.success or not report.exists():
            print(f"[DRC] kicad-cli failed: {getattr(res, 'stderr', '')}", file=sys.stderr)
            return None
        try:
            data = json.loads(report.read_text())
        except ValueError:
            print("[DRC] could not parse kicad-cli report", file=sys.stderr)
            return None
        n = len(data.get("violations", []))
        u = len(data.get("unconnected_items", []))
        if not quiet:
            print(f"[DRC] {n} violation(s), {u} unconnected item(s) in {out}")
        return {"violations": n, "unconnected": u}


def _board_min_clearance(pcb_path: Path) -> float:
    """The clearance DST's project demands, in mm.

    The Default netclass clearance of the ``.kicad_pro`` beside the board,
    raised to the board's minimum clearance.  A board with no project beside
    it (a ``REV:path`` spec, a lone file) gets KiCad's built-in default.
    """
    from kicad_tools.router.board_clearance_rules import BoardClearanceRules

    rules = BoardClearanceRules.from_board(pcb_path)
    value = rules.default_class_clearance()
    if rules.min_clearance is not None:
        value = max(value, rules.min_clearance)
    return value


def _load_circuit_spec(path: str) -> list[CircuitSelection]:
    """Read and validate a ``--circuit`` JSON file into selections."""
    from kicad_tools.pcb.transplant import circuit_selections_from_spec

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"cannot read --circuit {path}: {e}") from None
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise ValueError(f"--circuit {path} is not valid JSON: {e}") from None
    return circuit_selections_from_spec(doc)


def _xy(p: tuple[float, float]) -> str:
    return f"({p[0]:g}, {p[1]:g})"


def _print_circuit_report(result: CircuitTransplantResult, *, dry_run: bool, force: bool) -> None:
    from kicad_tools.pcb.transplant import describe_conflict

    for s in result.selections:
        nets = ", ".join(f"{a} -> {b}" for a, b in sorted(s.net_map.items()))
        print(
            f"[{s.name}] {', '.join(s.footprints)}; {nets}: "
            f"added {s.added_tracks} track(s)/{s.added_vias} via(s)"
        )
        for c in s.clipped:
            print(
                f"  clipped: {c.kind} on {c.layer} cut at {_xy(c.point)} "
                f"({c.src_net} -> {c.dst_net})"
            )
        for o in s.left_open:
            print(
                f"  left_open: {o.kind} end at {_xy(o.point)} on {o.layer} lands on no "
                "selected pad or kept via"
            )
        for m in s.mismatches:
            print(
                f"  mismatch: {m.incoming} end at {_xy(m.point)} lands on pad {m.pad} on net "
                f"{m.found or '<no net>'}, expected {m.expected}"
            )
        for conflict in s.conflicts:
            print(f"  conflict: {describe_conflict(conflict)}")
    n = len(result.conflicts)
    if not n:
        return
    if dry_run:
        print(f"[dry-run] {n} conflict(s): the write would be refused without --force")
    elif force:
        print(f"[force] wrote despite {n} conflict(s)")


def _dry_run_preview(
    dst_path: Path, boards: dict[str, PCB], scratch: Path, as_json: bool, doc: dict
) -> int:
    """Render the would-be result as a ``pcb diff`` of DST (nothing is written)."""
    from kicad_tools.cli.pcb_diff import run_pcb_diff

    preview = scratch / "would-be.kicad_pcb"
    boards["dst"].save(preview)
    if not as_json:
        print("[dry-run] nothing written; resulting change vs DST:")
        return run_pcb_diff(str(dst_path), str(preview))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_pcb_diff(str(dst_path), str(preview), fmt="json")
    try:
        doc["diff"] = json.loads(buf.getvalue())
    except ValueError:
        doc["diff"] = None
    print(json.dumps(doc, indent=2))
    return rc


def _run_circuit(
    boards: dict[str, PCB],
    dst_path: Path,
    selections: list[CircuitSelection],
    *,
    output: str | None,
    dry_run: bool,
    drc: bool,
    as_json: bool,
    force: bool,
    scratch: Path,
    fail: Callable[[str], int],
) -> int:
    """The ``--circuit`` branch of :func:`run_pcb_transplant` (same exit codes)."""
    from kicad_tools.pcb.transplant import TransplantError, plan_circuit

    src, dst = boards["src"], boards["dst"]
    min_clearance = _board_min_clearance(dst_path)
    try:
        plan = plan_circuit(src, dst, selections, min_clearance=min_clearance)
    except TransplantError as e:
        return fail(str(e))
    try:
        # A dry run previews what --force would write, conflicts included.
        result = plan.apply(dst, force=True) if dry_run else plan.apply(dst, force=force)
    except TransplantError as e:
        if as_json and e.report is not None:
            refused = {"error": str(e), **e.report.to_dict(), "min_clearance": min_clearance}
            print(json.dumps(refused, indent=2))
            return 1
        return fail(str(e))
    if not as_json:
        _print_circuit_report(result, dry_run=dry_run, force=force)
    doc: dict = {
        **result.to_dict(),
        "min_clearance": min_clearance,
        "force": force,
        "dry_run": dry_run,
        "output": None,
    }
    if dry_run:
        return _dry_run_preview(dst_path, boards, scratch, as_json, doc)

    assert output is not None
    out = Path(output)
    try:
        dst.save(out)
    except OSError as e:
        return fail(f"cannot write {output}: {e}")
    doc["output"] = str(out)
    if not as_json:
        print(f"Wrote {out}")
    if drc:
        doc["drc"] = _run_drc(out, quiet=as_json)
    if as_json:
        print(json.dumps(doc, indent=2))
    return 0


def run_pcb_transplant(
    src_spec: str,
    dst_spec: str,
    *,
    nets: Sequence[str],
    output: str | None,
    dry_run: bool = False,
    drc: bool = False,
    fmt: str = "text",
    circuit: str | None = None,
    force: bool = False,
) -> int:
    """Transplant; returns 0 done, 2 dry-run differs, 1 error.

    Exactly one of ``nets`` (whole nets, ``--nets``) and ``circuit`` (path to a
    JSON spec, ``--circuit``) selects the mode.  ``force`` writes a circuit
    transplant despite reported clearance conflicts.

    With ``fmt="json"`` stdout carries exactly one JSON document (an
    ``{"error": ...}`` document on failure); diagnostics go to stderr.
    """
    as_json = fmt == "json"

    def fail(msg: str) -> int:
        if as_json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 1

    from kicad_tools.pcb.transplant import TransplantError, transplant_nets
    from kicad_tools.schema.pcb import PCB

    if circuit is not None and _split_nets(nets):
        return fail("--nets and --circuit are mutually exclusive")
    names = _split_nets(nets)
    if circuit is None and not names:
        return fail("--nets requires at least one net name, or pass --circuit")
    if not dry_run and not output:
        return fail("-o/--output is required (DST is never modified in place)")

    selections: list[CircuitSelection] | None = None
    if circuit is not None:
        try:
            selections = _load_circuit_spec(circuit)
        except (ValueError, TransplantError) as e:
            return fail(str(e))

    with tempfile.TemporaryDirectory(prefix="kct-pcb-transplant-") as tmp:
        scratch = Path(tmp)
        paths: dict[str, Path] = {}
        boards: dict[str, PCB] = {}
        for label, spec in (("src", src_spec), ("dst", dst_spec)):
            try:
                paths[label] = resolve_side(spec, scratch, label)
                if paths[label].is_dir():
                    raise DiffSideError(f"{label}: {spec!r} is a directory, not a .kicad_pcb")
                boards[label] = PCB.load(paths[label])
            except DiffSideError as e:
                return fail(str(e))
            except Exception as e:  # noqa: BLE001 - any parse failure is a load error
                return fail(f"{label}: cannot load {spec}: {e}")

        if output and Path(output).resolve() == paths["dst"].resolve():
            return fail("-o must differ from DST (never modified in place)")

        if selections is not None:
            return _run_circuit(
                boards,
                paths["dst"],
                selections,
                output=output,
                dry_run=dry_run,
                drc=drc,
                as_json=as_json,
                force=force,
                scratch=scratch,
                fail=fail,
            )

        try:
            result = transplant_nets(boards["src"], boards["dst"], names)
        except TransplantError as e:
            return fail(str(e))

        net_docs = {
            name: {
                "removed_tracks": c.removed_tracks,
                "removed_vias": c.removed_vias,
                "added_tracks": c.added_tracks,
                "added_vias": c.added_vias,
                "src_has_copper": (c.added_tracks + c.added_vias) > 0,
            }
            for name, c in sorted(result.nets.items())
        }
        doc: dict = {"nets": net_docs, "dry_run": dry_run, "output": None}

        for name, c in sorted(result.nets.items()):
            note = (
                " (SRC has no copper on this net; DST's was removed)"
                if (c.added_tracks + c.added_vias == 0)
                else ""
            )
            if as_json:
                continue
            print(
                f"{name}: removed {c.removed_tracks} track(s)/{c.removed_vias} via(s), "
                f"added {c.added_tracks} track(s)/{c.added_vias} via(s){note}"
            )

        if dry_run:
            return _dry_run_preview(paths["dst"], boards, scratch, as_json, doc)

        assert output is not None
        out = Path(output)
        try:
            boards["dst"].save(out)
        except OSError as e:
            return fail(f"cannot write {output}: {e}")
        doc["output"] = str(out)
        if not as_json:
            print(f"Wrote {out}")

    if drc:
        doc["drc"] = _run_drc(out, quiet=as_json)
    if as_json:
        print(json.dumps(doc, indent=2))
    return 0
