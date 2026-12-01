"""``kct transient-rearm-check``: fresh per-channel command edges after a re-arm (#11278).

Level checks at fixed offsets pass a capture in which a gate command was
already high *before* the re-arm and never produced its own edge; this command
applies a user-declared rule (fault, arm, channels, timing tolerance) to a
time-aligned CSV capture and reports, per re-arm epoch and channel, whether
that channel's own command signal crossed after the arm edge, with the rows
that bracket every crossing as the witness. Read-only: nothing is written.

Machine output follows the canonical idiom (#4674): ``--format json`` emits
one JSON document on stdout carrying the report, ``{"error": ...}`` on the
refusal paths. Exit codes: 0 when every enabled channel passes, 1 on any
``fail`` or refused input, 2 when nothing fails but a verdict is
``indeterminate``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from ..format_options import FORMAT_JSON, emit_json

_COMMAND = "transient-rearm-check"


def _fail(as_json: bool, message: str) -> int:
    """Report a refusal as a document (JSON) or prose (text)."""
    if as_json:
        emit_json({"command": _COMMAND, "error": message, "success": False})
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def _text_report(report: dict) -> str:
    capture, rule = report["capture"], report["rule"]
    lines = [
        f"{report['command']}: {capture['path']} vs {rule['path']}",
        f"  capture sha256 {capture['sha256']} ({capture['rows']} rows)",
        f"  rule sha256 {rule['sha256']}",
        f"  {report['conventions']['crossing_time']}; {report['conventions']['rows']}",
    ]
    if not report["epochs"]:
        lines.append("  no re-arm epoch: the capture holds no arm crossing")
    for epoch in report["epochs"]:
        fault = (
            "none"
            if epoch["fault_time_s"] is None
            else f"{epoch['fault_time_s']:.6e} s (row {epoch['fault_row']})"
        )
        lines.append(
            f"  epoch {epoch['epoch']}: fault {fault} -> arm "
            f"{epoch['arm_time_s']:.6e} s (row {epoch['arm_row']})"
        )
        for channel in epoch["channels"]:
            lines.append(
                f"    {channel['channel']:<16} {channel['verdict']:<13} {channel['reason']}"
            )
            lines.append(f"      {channel['detail']}")
    summary = report["summary"]
    lines.append(
        f"  verdict: {report['verdict']} ({summary['pass']} pass, {summary['fail']} fail, "
        f"{summary['indeterminate']} indeterminate, {summary['not_enabled']} not_enabled)"
    )
    return "\n".join(lines)


def run_transient_rearm_check_command(args) -> int:
    """Handle ``transient-rearm-check``.  Returns the process exit code."""
    from kicad_tools.analysis.rearm_edges import RuleError, check_rearm_edges

    as_json = getattr(args, "format", "text") == FORMAT_JSON
    try:
        report = check_rearm_edges(Path(args.capture), Path(args.rule))
    except RuleError as exc:
        return _fail(as_json, str(exc))
    if as_json:
        emit_json(report)
    else:
        print(_text_report(report))
    return int(report["exit_code"])
