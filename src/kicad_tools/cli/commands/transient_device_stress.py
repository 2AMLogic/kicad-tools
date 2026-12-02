"""``kct transient-device-stress``: simultaneous MOSFET Vds x Id witnesses (#11485).

Per declared device, reports the peak forward-quadrant ``Vds x Id`` taken at
one capture row, reverse conduction and terminal energy kept apart from channel
dissipation, power-threshold time spans, sample spacing and capture provenance,
and optionally a comparison with a single-pulse SOA polyline.  Read-only apart
from ``-o``; nothing is judged beyond what the spec declares.

Machine output follows the canonical idiom (#4674): ``--format json`` emits
one JSON document on stdout -- the report itself -- with
``{"command", "error", "success": false}`` on the failure paths; a refusal
exits 1 and writes nothing, ``-o`` included.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

from ..format_options import FORMAT_JSON, emit_json

COMMAND = "transient-device-stress"


def _fail(as_json: bool, message: str) -> int:
    """Report a refusal as a document (JSON) or prose (text)."""
    if as_json:
        emit_json({"command": COMMAND, "error": message, "success": False})
    else:
        print(f"Error: {message}", file=sys.stderr)
    return 1


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:g}"


def _text_report(report: dict) -> str:
    spec = report["inputs"]["spec"]
    lines = [f"{COMMAND}: {spec['path']} (sha256 {spec['sha256'][:12]})"]
    for dev in report["devices"]:
        cap, cov = dev["capture"], dev["coverage"]
        lines.append("")
        lines.append(f"  {dev['id']}  case {dev['case_id']}")
        lines.append(f"    capture {cap['path']} (sha256 {cap['sha256'][:12]}, {cap['rows']} rows)")
        lines.append(
            f"    coverage {cov['sample_count']} samples, {_fmt(cov['first_time_s'])} s .. "
            f"{_fmt(cov['last_time_s'])} s, step {_fmt(cov['min_step_s'])} .. "
            f"{_fmt(cov['max_step_s'])} s"
        )
        peak = dev["peak_forward_power"]
        if peak is None:
            lines.append("    peak forward Vds x Id: none (no forward-quadrant sample)")
        else:
            ties = f"; {peak['tie_count']} tied rows" if peak["tie_count"] > 1 else ""
            lines.append(
                f"    peak forward Vds x Id {_fmt(peak['power_w'])} W at row {peak['row_index']}, "
                f"t = {_fmt(peak['time_s'])} s (Vds {_fmt(peak['vds_v'])} V, "
                f"Id {_fmt(peak['id_a'])} A{ties})"
            )
        energy = dev["terminal_energy"]
        rev = dev["reverse_conduction"]
        lines.append(
            f"    terminal energy (not channel dissipation): forward "
            f"{_fmt(energy['forward_terminal_energy_j'])} J, reverse conduction "
            f"{_fmt(energy['reverse_conduction_energy_j'])} J ({rev['sample_count']} samples), "
            f"negative {_fmt(energy['negative_terminal_energy_j'])} J, net "
            f"{_fmt(energy['net_terminal_energy_j'])} J"
        )
        thr = dev["power_threshold"]
        if thr is not None:
            lines.append(
                f"    >= {_fmt(thr['power_threshold_w'])} W: {thr['above_threshold_sample_count']} "
                f"samples in {len(thr['spans'])} spans, total {_fmt(thr['total_span_duration_s'])} s"
            )
        soa = dev["soa"]
        if soa is not None:
            worst = soa["worst_exceedance_witness"] or soa["max_ratio_witness"]
            where = (
                ""
                if worst is None
                else f"; worst ratio {_fmt(worst['ratio'])} at row {worst['row_index']}"
            )
            undef = soa["undefined_domain"]
            lines.append(
                f"    SOA: {soa['status']} ({soa['exceeded_sample_count']} samples over, "
                f"{undef['below_min_count'] + undef['above_max_count']} outside the curve's "
                f"voltage domain){where}"
            )
        for gap in dev["information_gaps"]:
            lines.append(f"    information gap [{gap['code']}]: {gap['message']}")
    summary = report["summary"]
    lines.append("")
    lines.append(
        f"  {summary['devices']} devices, {summary['devices_exceeding_soa']} exceeding SOA, "
        f"{summary['devices_with_information_gaps']} with information gaps"
    )
    return "\n".join(lines)


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temp file so a failure leaves nothing behind."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def run_transient_device_stress_command(args) -> int:
    """Handle ``transient-device-stress``.  Returns the process exit code."""
    from kicad_tools.analysis.transient_device_stress import (
        DeviceStressError,
        build_device_stress_report,
    )

    as_json = getattr(args, "format", "text") == FORMAT_JSON
    capture = Path(args.capture) if getattr(args, "capture", None) else None
    try:
        report = build_device_stress_report(Path(args.spec), capture)
    except DeviceStressError as exc:
        return _fail(as_json, str(exc))

    if args.output:
        out = Path(args.output)
        try:
            _write_atomic(out, json.dumps(report, indent=2, sort_keys=True) + "\n")
        except OSError as exc:
            return _fail(as_json, f"cannot write report {out}: {exc}")

    if as_json:
        emit_json(report)
    else:
        print(_text_report(report))
    return 0
