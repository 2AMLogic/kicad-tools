"""``kct transient-pair-stress``: time-aligned pair stress with witness rows (#11273).

Reports, per net pair, the largest *simultaneous* |V(a) - V(b)| over a
time-aligned CSV transient capture with the actual witness row, beside the
independent range bound (``max(a)-min(b)`` / ``max(b)-min(a)``) that the
per-net ``{min, max}`` voltage maps of #4411 imply.  Nets that move together
(common mode) are overstated by the range bound; the witness shows when the
pair really reached its stress.  The caller labels the capture class
(``--class fault | switching_transient | working_voltage``); it is recorded
only -- no insulation or creepage rule is applied, and the
``voltage-map-merge`` / ``--voltage-map`` workflow is untouched.

Machine output follows the canonical idiom (#4674): ``--format json`` emits
one JSON document on stdout -- the report itself -- with
``{"error": ...}`` on the failure paths and unchanged exit codes; a refusal
writes nothing, ``-o`` included.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ..format_options import FORMAT_JSON, emit_json

COMMAND = "transient-pair-stress"


def _fail(as_json: bool, message: str) -> int:
    """Report a refusal as a document (JSON) or prose (text)."""
    if as_json:
        emit_json({"command": COMMAND, "error": message, "success": False})
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def parse_channel_specs(specs: list[str]) -> dict[str, str]:
    """Parse repeatable ``CHANNEL=NET`` arguments into ``{channel: net}``."""
    mapping: dict[str, str] = {}
    for spec in specs:
        channel, sep, net = spec.partition("=")
        channel, net = channel.strip(), net.strip()
        if not sep or not channel or not net:
            raise ValueError(f"--channel expects CHANNEL=NET (got {spec!r})")
        if channel in mapping and mapping[channel] != net:
            raise ValueError(
                f"channel '{channel}' is mapped twice (to '{mapping[channel]}' and '{net}')"
            )
        mapping[channel] = net
    if not mapping:
        raise ValueError("at least one --channel CHANNEL=NET mapping is required")
    return mapping


def _fmt(value: float) -> str:
    return f"{value:g}"


def _print_text(report: dict) -> None:
    ref = report["inputs"]["reference"]
    if ref["kind"] == "note":
        reference = f"note '{ref['note']}'"
    else:
        reference = f"{ref['kind']} '{ref['name']}'"
    print(
        f"Transient pair stress -- capture class {report['capture_class']} "
        "(recorded only; no insulation rule is applied)"
    )
    print(f"Reference: {reference}")
    for cap in report["inputs"]["captures"]:
        case = f", case {cap['case_id']}" if cap["case_id"] is not None else ""
        print(f"Capture: {cap['path']} (sha256 {cap['sha256'][:12]}, {cap['rows']} samples{case})")
    cov = report["coverage"]
    print(
        f"Coverage: {cov['sample_count']} samples, {_fmt(cov['first_time_s'])} s .. "
        f"{_fmt(cov['last_time_s'])} s, step {_fmt(cov['min_step_s'])} .. "
        f"{_fmt(cov['max_step_s'])} s; units V, s"
    )
    for pair in report["pairs"]:
        net_a, net_b = pair["nets"]
        ch_a, ch_b = pair["channels"]
        w = pair["witness"]
        bound = pair["range_bound"]
        ties = f"; {w['tie_count']} tied rows" if w["tie_count"] > 1 else ""
        print()
        print(f"  {net_a} <-> {net_b}   ({ch_a}, {ch_b})")
        print(
            f"    max |dV| {_fmt(pair['max_abs_dv'])} V at row {w['row_index']}, "
            f"t = {_fmt(w['time_s'])} s: dV = {_fmt(w['dv_signed'])} V "
            f"({net_a} = {_fmt(w['nodes'][net_a]['value'])} V, "
            f"{net_b} = {_fmt(w['nodes'][net_b]['value'])} V{ties})"
        )
        print(
            f"    range bound {_fmt(bound['max_abs_dv'])} V "
            f"(max(a)-min(b) = {_fmt(bound['max_a_minus_min_b'])} V, "
            f"max(b)-min(a) = {_fmt(bound['max_b_minus_min_a'])} V; "
            f"overstates the simultaneous peak by {_fmt(pair['range_bound_excess'])} V)"
        )


def run_transient_pair_stress_command(args) -> int:
    """Handle ``transient-pair-stress``.  Returns the process exit code."""
    from kicad_tools.creepage.transient_stress import (
        TransientStressError,
        build_pair_stress_report,
    )

    as_json = getattr(args, "format", "text") == FORMAT_JSON

    try:
        mapping = parse_channel_specs(list(args.channels))
        report = build_pair_stress_report(
            list(args.captures),
            mapping,
            capture_class=args.capture_class,
            reference=args.reference,
            reference_note=args.reference_note,
            time_column=args.time_column,
            case_column=args.case_column,
            pairs=list(args.pair) if args.pair else None,
        )
    except (TransientStressError, ValueError) as e:
        return _fail(as_json, str(e))

    if args.output:
        out = Path(args.output)
        try:
            out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        except OSError as e:
            return _fail(as_json, f"cannot write report {out}: {e}")

    if as_json:
        emit_json(report)
    else:
        _print_text(report)
    return 0
