"""``kct creepage-coverage OLD NEW`` command handler (Issue #10909).

Read-only preflight for a grouped creepage review of a board revision: lists
the nets whose copper changed between OLD and NEW and, for the declared
required peer groups, the changed-net/peer pairs the ``--pair-groups``
selection never asks for -- the gap that let a revised net listed only as a
peer go unmeasured against the other peers and the board outline.  The
computation lives in :mod:`kicad_tools.creepage.coverage`; nothing is measured.

Each side is a ``.kicad_pcb`` path or a ``REV:path`` git spec, resolved by the
same loader as ``kct pcb diff`` / ``kct check --diff``.

Exit codes: ``0`` the check ran -- also when pairs are missing, so an
intentional partial screen keeps working; ``2`` pairs are missing and
``--fail-on-missing`` was given; ``1`` an input could not be read.

Machine output (``--format json``, issue #4674): one document with
``changed_nets``, ``required_pairs`` and ``missing_pairs``; failures emit
``{"error": ..., "success": false}`` with exit 1.  See
``docs/reference/machine-output.md``.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from ..format_options import FORMAT_JSON, emit_json, stdout_to_stderr_when

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kicad_tools.creepage.coverage import CoverageResult

#: Exit code under ``--fail-on-missing`` when the selection leaves pairs
#: unmeasured (the "something differs" code of the diff-like commands; ``1``
#: stays reserved for inputs that could not be read).
EXIT_MISSING = 2


def _fail(as_json: bool, message: str) -> int:
    """Report an input failure as a document (JSON) or prose (text)."""
    if as_json:
        emit_json({"command": "creepage-coverage", "error": message, "success": False})
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def _print_text(
    result: CoverageResult, old_spec: str, new_spec: str, *, fail_on_missing: bool
) -> None:
    from kicad_tools.creepage.coverage import NOT_REQUESTED

    print(f"kct creepage-coverage: {old_spec} -> {new_spec}")
    print(f"Peer groups ({len(result.peer_groups)}): {', '.join(result.peer_groups)}")
    if result.states:
        print(f"States ({len(result.states)}): {', '.join(result.states)}")
    changed = ", ".join(result.changed_nets) if result.changed_nets else "none"
    print(f"Changed-copper nets ({len(result.changed_nets)}): {changed}")
    print(
        f"Required pairs: {len(result.required_pairs)} (changed net x required peer); "
        f"the selection requests {result.requested_pair_count} pair(s) in total"
    )

    missing = result.missing_pairs
    print(f"Missing pairs: {len(missing)}")
    if missing:
        show_states = bool(result.states)
        labels = [f"{m.nets[0]} vs {m.nets[1]}" for m in missing]
        width = max(len("Net pair"), *(len(label) for label in labels))
        header = f"  {'Net pair':<{width}}  {'Reason':<16}"
        if show_states:
            header += "States"
        print(header.rstrip())
        print(f"  {'-' * (len(header.rstrip()) - 2)}")
        for label, m in zip(labels, missing, strict=True):
            row = f"  {label:<{width}}  {m.reason:<16}"
            if show_states:
                row += f"{', '.join(m.states)}"
            print(row.rstrip())
            if m.reason != NOT_REQUESTED:
                print(f"  {'':<{width}}  {m.detail}")

    if not result.changed_nets:
        print("COMPLETE: no net changed copper between OLD and NEW; no pair is required.")
    elif not result.required_pairs:
        print("COMPLETE: no required pair (every declared peer is itself a changed net).")
    elif not missing:
        covered = "the selection requests every required pair"
        if result.states:
            covered += ", and every endpoint has a potential in each selected state"
        print(f"COMPLETE: {covered}.")
    else:
        note = (
            f"exit {EXIT_MISSING} (--fail-on-missing)"
            if fail_on_missing
            else "exit 0; pass --fail-on-missing to fail on this"
        )
        print(
            f"INCOMPLETE: {len(missing)} of {len(result.required_pairs)} required pair(s) "
            f"have no comparison in the selection ({note})."
        )


def run_creepage_coverage_command(args) -> int:
    """Handle ``creepage-coverage``.  Returns the process exit code."""
    from kicad_tools.cli.check_diff import DiffSideError, resolve_side
    from kicad_tools.creepage.coverage import (
        compute_coverage,
        load_peer_groups,
        merge_peer_groups,
    )
    from kicad_tools.creepage.engine import load_voltage_sidecar
    from kicad_tools.creepage.pair_groups import load_group_pairs
    from kicad_tools.schema.pcb import PCB

    as_json = getattr(args, "format", "text") == FORMAT_JSON
    fail_on_missing = bool(getattr(args, "fail_on_missing", False))
    old_spec, new_spec = args.old, args.new

    declarations = []
    for path in map(Path, args.peers):
        try:
            declarations.append(load_peer_groups(path))
        except (OSError, ValueError) as exc:
            return _fail(as_json, f"reading --peers {path}: {exc}")
    try:
        peers = merge_peer_groups(declarations)
    except ValueError as exc:
        return _fail(as_json, f"--peers: {exc}")

    requested = [(a, b) for a, b in (getattr(args, "pairs", None) or [])]
    for group_file in getattr(args, "pair_groups", None) or []:
        try:
            requested.extend(load_group_pairs(Path(group_file)))
        except (OSError, ValueError) as exc:
            return _fail(as_json, f"reading --pair-groups {group_file}: {exc}")

    states: dict[str, dict] = {}
    for arg in getattr(args, "state", None) or []:
        name, sep, file = arg.partition("=")
        if not sep or not name.strip() or not file or name in states:
            return _fail(
                as_json, "each --state requires a unique name and a voltage-map file, NAME=FILE"
            )
        path = Path(file)
        if not path.exists():
            return _fail(as_json, f"state {name!r}: voltage-map file not found: {path}")
        try:
            states[name] = load_voltage_sidecar(path)
        except (OSError, ValueError) as exc:
            return _fail(as_json, f"state {name!r}: reading {path}: {exc}")

    boards: dict[str, PCB] = {}
    with tempfile.TemporaryDirectory(prefix="kct-creepage-coverage-") as tmp:
        scratch = Path(tmp)
        for label, spec in (("old", old_spec), ("new", new_spec)):
            try:
                path = resolve_side(spec, scratch, label)
            except DiffSideError as exc:
                return _fail(as_json, str(exc))
            if path.is_dir():
                return _fail(as_json, f"{label}: {spec!r} is a directory, not a .kicad_pcb")
            # Loader warnings must not corrupt a ``--format json`` document,
            # and neither may the failure document emitted after this block.
            load_error: str | None = None
            with stdout_to_stderr_when(as_json):
                try:
                    boards[label] = PCB.load(path)
                except Exception as exc:  # noqa: BLE001 - any parse failure is a load error
                    load_error = f"{label}: cannot load {spec}: {exc}"
            if load_error is not None:
                return _fail(as_json, load_error)

        try:
            result = compute_coverage(
                boards["old"], boards["new"], peers=peers, requested=requested, states=states
            )
        except ValueError as exc:
            return _fail(as_json, f"invalid voltage map: {exc}")

    if as_json:
        emit_json(
            {
                "command": "creepage-coverage",
                "old": old_spec,
                "new": new_spec,
                "fail_on_missing": fail_on_missing,
                **result.to_dict(),
                "success": True,
            }
        )
    else:
        _print_text(result, old_spec, new_spec, fail_on_missing=fail_on_missing)

    return EXIT_MISSING if fail_on_missing and not result.complete else 0
