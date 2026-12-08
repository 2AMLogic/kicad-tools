"""Scriptable manufacturing-readiness runner (``kct readiness``, issue #4977).

This module is the **producer** side of the hash-bound gallery evidence that
:func:`kicad_tools.cli.board_readiness.read_readiness` validates.  Until now
nothing under ``src/`` wrote ``output/readiness.json`` — a complete report had
to be assembled by hand, gate by gate, by an agent following the
``.claude/commands/kct/manufacturing-readiness.md`` and
``.claude/commands/kct/tapeout.md`` checklists.  This command scripts those two
contracts.

Design constraints:

* **Preserve the release.** Verification never regenerates shipped files.
  Generic generation operates on a snapshot and publishes only after success.
* **Independent measurements.** Retain saved copper and a separately executed
  native refill with project context. Area agreement alone is not electrical
  completeness. Check both snapshots with native DRC without another refill.
* **Orchestrate existing engines.** Use ``kct check``, native KiCad and the
  manufacturing exporter through the injectable :class:`Engines` bundle.
* **Parse findings, not just exit codes.** A successful native invocation
  with error findings or unconnected items is a failed gate.
* **Never silently ready.**  There is no bypass flag.  A gate that cannot run
  produces ``not_run`` plus a named blocker and a non-zero exit; a gate that
  fails produces ``failed`` plus a named blocker.  ``ready`` requires every
  applicable gate to have passed.
* **Bind the engine, not just the board.**  Each report records an
  :class:`EngineFingerprint` (release/commit + dirty-source digest, native
  KiCad version, resolved rule/profile identity) so a changed checker engine
  cannot silently imply re-qualification of old evidence.  See
  ``docs/board-json-schema.md`` → "Engine fingerprint".

The emitted document is the readiness-v1 schema documented in
``docs/board-json-schema.md``; the runner re-reads its own output through
``read_readiness()`` before returning, so a report this command calls ``ready``
is a report the gallery's validator accepts.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache, partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from kicad_tools.analysis.routing_quality import (
    RULE_OFF_AXIS_LENGTH_WARNING,
    off_axis_layer_warning_count,
)
from kicad_tools.cli.commands.readiness import add_readiness_voltage_map
from kicad_tools.core.package_publication import (
    PUBLICATION_HOLD_PREFIX,
    PublicationRegion,
    publish_regions,
)
from kicad_tools.core.package_publication import (
    PublicationBusy as ReadinessPublicationBusy,
)
from kicad_tools.core.package_publication import (
    inventory_changes as _inventory_changes,
)
from kicad_tools.core.package_publication import (
    is_publication_hold as _is_private_hold,
)
from kicad_tools.core.package_publication import (
    publication_lock as _publication_lock,
)
from kicad_tools.core.package_publication import (
    sha256_file as _sha256_file,
)
from kicad_tools.core.package_publication import (
    with_changes as _with_changes,
)
from kicad_tools.exceptions import FileFormatError
from kicad_tools.sexp import ParseError, parse_file

from .board_readiness import (
    ReadinessLayout,
    board_directory_for_pcb,
    declared_readiness_layout,
    read_readiness,
    readiness_input_hash,
    readiness_input_hash_matches,
    validate_source_pcb,
)
from .format_options import FORMAT_JSON, add_format_flag, emit_json, stdout_to_stderr_when
from .kicad_toolchain import (
    KiCadEnvironmentError,
    canonical_drc_report,
    evidence_toolchain,
    require_library_environment,
)
from .known_issues import (
    KNOWN_ISSUES_FILENAME,
    KnownIssueError,
    defects,
    error_identity,
    known_error_allowance,
    merge_known_issues,
    parse_known_issue,
    validate_known_issues,
)

if TYPE_CHECKING:
    from kicad_tools.audit import IsolationStatus
    from kicad_tools.config import DeclaredHvState
    from kicad_tools.export.project_identity import ArchiveLayout

logger = logging.getLogger(__name__)

__all__ = [
    "ASSEMBLY_AFFECTING_RULES",
    "CheckOutcome",
    "EngineFingerprint",
    "EvidenceEnvironmentError",
    "EngineRun",
    "Engines",
    "FillComparison",
    "FillRefillUnavailable",
    "ReadinessOptions",
    "ReadinessResult",
    "build_report",
    "compare_fill_areas",
    "main",
    "readiness_layout",
    "require_saved_fill_matches_refill",
    "resolve_options",
    "run_readiness",
    "saved_vs_refilled",
]

SCHEMA_VERSION = 1

STATUS_READY = "ready"
STATUS_BLOCKED = "blocked"
STATUS_UNVERIFIED = "unverified"

PASSED = "passed"
FAILED = "failed"
NOT_RUN = "not_run"

#: The four checks ``read_readiness()`` requires by name for a ``ready`` verdict.
REQUIRED_CHECKS = ("kct_check", "native_drc", "artifacts", "bom")

#: Warning rules that are genuine assembly risks (tapeout Gate 4b).  A floor,
#: not a ceiling — a nonzero count here must be explicitly acknowledged with
#: ``--ack-warnings`` before the bundle can be called upload-ready (#4614).
ASSEMBLY_AFFECTING_RULES = frozenset(
    {
        "silk_over_copper",
        "silk_hole_overlap",
        "silkscreen_line_width",
        "silk_edge_clearance",
        "silk_overlap",
        "silkscreen_text_height",
        "silkscreen_text_thickness",
        "silk_ref_obscured",
        # Issue #7204: a footprint with no courtyard was never tested for
        # overlap, which is a pick-and-place risk until someone looks.
        "courtyard_missing",
        # Issue #8532: no global fiducials / no revision on the silkscreen.
        "fiducials_missing",
        "board_id_missing",
        # Issue #8884: a layer dominated (by length) by off-axis copper.
        "routing_quality_off_axis_length",
        # Issue #10172: warning-band THT/anchor-via to SMD-pad spacing is a
        # wave/selective-solder and rework hazard until acknowledged.
        "tht_smd_spacing",
    }
)

#: Rule-id prefixes/names for avoidable copper (tapeout trace-quality gate,
#: Issue #8633).  These stay advisory in ``known_warnings.NON_GATING_RULE_PREFIXES``
#: (the generic strict gate is unchanged); the readiness gate refuses a
#: nonzero count after cleanup unless acknowledged with a reason.
TRACE_QUALITY_PREFIXES: tuple[str, ...] = ("redundant_copper", "via_dangling")


def is_trace_quality_rule(rule: str) -> bool:
    """True for ``redundant_copper_*`` and ``via_dangling``."""
    return any(rule == p or rule.startswith(p + "_") for p in TRACE_QUALITY_PREFIXES)


#: Values that look like a part number but carry no procurement identity.
#: An assembly BOM containing any of these is not orderable.
PLACEHOLDER_PART_IDS = frozenset(
    {
        "",
        "-",
        "--",
        "?",
        "???",
        "0",
        "fixme",
        "n/a",
        "na",
        "none",
        "null",
        "placeholder",
        "tba",
        "tbc",
        "tbd",
        "todo",
        "x",
        "xx",
        "xxx",
        "xxxx",
    }
)

#: Column headers that carry a fab-orderable procurement identifier.
PART_ID_COLUMNS = ("lcsc part #", "lcsc", "lcsc part", "mpn", "part number", "supplier part")

#: Per-layer filled-copper area (mm^2) by which a saved board may differ from a
#: freshly refilled copy before the two are considered out of sync.
DEFAULT_FILL_TOLERANCE_MM2 = 0.01

_ARCHIVE_NAME = "manufacturing.zip"
_EVIDENCE_DIRNAME = "readiness"
_REPORT_NAME = "readiness.json"
#: Fixed member timestamp for archives this producer writes (ZIP's epoch).
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _polygon_area(points: Sequence[tuple[float, float]]) -> float:
    """Absolute shoelace area of a closed polygon in mm^2."""
    if len(points) < 3:
        return 0.0
    total = 0.0
    for index, (x1, y1) in enumerate(points):
        x2, y2 = points[(index + 1) % len(points)]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def _read_json(path: Path) -> dict:
    """Load a JSON object, returning ``{}`` for any unreadable input."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Engine plumbing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineRun:
    """Outcome of one engine invocation.

    ``ok`` means *the engine executed and produced its artifact* — never "the
    design passed".  Verdicts are derived by the gates from the engine's
    report, never from this flag alone.
    """

    ok: bool
    detail: str = ""
    returncode: int = 0


class EvidenceEnvironmentError(RuntimeError):
    """The environment, not the board, kept the LCSC lookups from being checked.

    Raised when the bundle's stock lookups ran without a usable offline parts
    catalog (issue #10646), so its procurement evidence describes the host
    that ran the export rather than the board.  Producers stop and write
    nothing, exactly as for :class:`KiCadEnvironmentError` (issue #6962).
    """


def _run_kct_check(
    pcb: Path, manufacturer: str, report_path: Path, extra: Sequence[str]
) -> EngineRun:
    """Run ``kct check --mfr <tier> --output <report>`` in-process."""
    from . import check_cmd

    argv = [str(pcb), "--mfr", manufacturer, "--output", str(report_path), *extra]
    try:
        with stdout_to_stderr_when(True):
            code = check_cmd.main(argv, gerber_source_date_epoch=_readiness_gerber_epoch())
    except SystemExit as exc:  # pragma: no cover - argparse bail-out
        code = int(exc.code or 0)
    except Exception as exc:  # pragma: no cover - defensive
        return EngineRun(ok=False, detail=f"kct check raised {type(exc).__name__}: {exc}")
    if not report_path.is_file():
        return EngineRun(ok=False, detail="kct check wrote no JSON report", returncode=code)
    # Issue #8826: record the exact invocation so a Gate 1 mismatch against a
    # hand-run ``kct check`` (e.g. a differing ``--copper``) is diagnosable.
    # Paths are elided (``<pcb>``/``<report>``): they are throw-away and would
    # make hash-bound evidence irreproducible (#6076).
    invocation = " ".join(["kct", "check", "<pcb>", "--mfr", manufacturer, *extra])
    return EngineRun(ok=True, detail=invocation, returncode=code)


def _declared_copper_weights(pcb_path: Path) -> dict[str, float | None]:
    """Outer/inner copper weight (oz) the manufacturer floors derive from (Issue #8836)."""
    try:
        from kicad_tools.schema.pcb import PCB

        from .check_cmd import stackup_copper_oz

        outer, inner = stackup_copper_oz(PCB.load(str(pcb_path)))
    except Exception:  # noqa: BLE001 - receipt metadata must not fail readiness
        return {"outer_oz": None, "inner_oz": None}
    return {"outer_oz": outer, "inner_oz": inner}


def _declared_reference_height_deviation(options: ReadinessOptions) -> dict[str, Any] | None:
    """The project's declared designator-height deviation, or ``None`` (Issue #9448).

    Present only when ``project.kct`` declares a reference-designator height
    below the target fab's silkscreen text-height floor -- the one case where
    ``silkscreen_text_height`` is relaxed for designators.  Reported in the
    manifest and README so a sign-off never carries the relaxation silently.
    """
    from kicad_tools.sync.discover import resolve_declared_reference_height_for_pcb

    declared = resolve_declared_reference_height_for_pcb(options.pcb)
    if declared is None:
        return None
    try:
        from kicad_tools.manufacturers import get_profile

        fab_floor = get_profile(options.manufacturer).get_design_rules(2).min_silkscreen_height_mm
    except Exception:  # noqa: BLE001 - receipt metadata must not fail readiness
        return None
    if declared >= fab_floor:
        return None
    return {
        "rule": "silkscreen_text_height",
        "scope": "reference designators",
        "declared_min_height_mm": declared,
        "fab_min_height_mm": fab_floor,
        "source": "project.kct requirements.manufacturing.silkscreen_min_reference_height_mm",
    }


def _run_native_drc(pcb: Path, report_path: Path) -> EngineRun:
    """Inspect exactly the saved candidate; independent refill has its own gate."""
    from kicad_tools.drc import DRCReport

    raw = report_path.with_name(report_path.stem + "-raw.json")
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.unlink(missing_ok=True)
    run = _run_kicad_cli(
        [
            "pcb",
            "drc",
            "--format",
            "json",
            "--severity-all",
            "--units",
            "mm",
            "--output",
            str(raw),
            str(pcb),
        ],
        raw,
    )
    payload: dict[str, Any] = {
        "ran": False,
        "pcb_sha256": _sha256_file(pcb),
        "refill_during_check": False,
    }
    try:
        if not run.ok or run.returncode != 0:
            raise ValueError(run.detail or f"native DRC exited {run.returncode}")
        data = json.loads(raw.read_text())
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key), list) for key in ("violations", "unconnected_items")
        ):
            raise ValueError("native DRC report lacks violation/connectivity arrays")
        for entry in data["violations"] + data["unconnected_items"]:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("type"), str)
                or entry.get("severity") not in {"error", "warning", "ignore", "info"}
                or not isinstance(entry.get("items"), list)
            ):
                raise ValueError("native DRC report contains a malformed finding")
        # Issue #6962: a missing library table is an environment error, never
        # evidence; and kicad-cli's finding order is not stable between runs.
        require_library_environment(data, source=f"native DRC of {pcb.name}")
        raw.write_text(json.dumps(canonical_drc_report(data), indent=4, ensure_ascii=False) + "\n")
        report = DRCReport.load(raw)
        errors = [v for v in report.violations if v.is_error]
        by_type: dict[str, int] = {}
        all_by_type: dict[str, int] = {}
        for violation in report.violations:
            all_by_type[violation.type_str] = all_by_type.get(violation.type_str, 0) + 1
        for violation in errors:
            by_type[violation.type_str] = by_type.get(violation.type_str, 0) + 1
        opens = report.unconnected_item_count
        # Issue #7188: the gate counts only *error*-severity opens, via the
        # shared ``DRCReport.blocking_count``; ``unconnected_count`` keeps
        # meaning every open (informational, evidence schema unchanged).
        error_opens = sum(1 for v in report.unconnected_items if v.is_error)
        if error_opens:
            by_type["unconnected_items"] = error_opens
        payload.update(
            ran=True,
            error_count=report.blocking_count,
            by_type=by_type,
            all_by_type=all_by_type,
            unconnected_count=opens,
            reason="ok",
            note=None,
        )
        result = EngineRun(True)
    except KiCadEnvironmentError:
        raw.unlink(missing_ok=True)
        report_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        payload["note"] = str(exc)
        result = EngineRun(False, str(exc))
    report_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return result


#: Gerber creation date readiness stamps when ``SOURCE_DATE_EPOCH`` is unset
#: (1980-01-01T00:00:00Z, the ZIP epoch).  Policy local to the Gerber plot so
#: ``gerbers/gerbers.zip`` is a pure function of the board (Issue #10174);
#: sign-off timestamps keep their real wall-clock meaning.
READINESS_GERBER_EPOCH = 315532800


def _readiness_gerber_epoch() -> datetime:
    """Gerber creation date: a valid ``SOURCE_DATE_EPOCH``, else the constant."""
    raw = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if raw.isdigit():
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return datetime.fromtimestamp(READINESS_GERBER_EPOCH, tz=timezone.utc)


def _run_export(
    pcb: Path,
    manufacturer: str,
    output_dir: Path,
    assembly: bool,
    merge_lcsc_from: Path | None = None,
    quantity: int | None = None,
    inventory_covered: frozenset[str] | None = None,
    schematic: Path | None = None,
    project_root: Path | None = None,
    net_class_map: Path | None = None,
) -> EngineRun:
    """Generate a generic bundle without changing the already-checked project rules.

    *schematic* is the selected root schematic; without it the exporter would
    pick whichever schematic sits next to the PCB for the BOM (#10107).
    """
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig

    try:
        config = ManufacturingConfig(
            output_dir=output_dir,
            include_bom=assembly,
            include_pnp=assembly,
            emit_drc_constraints=False,
            net_class_map_path=net_class_map,
            archive_current_paths=False,
            project_root=project_root,
            merge_lcsc_from=merge_lcsc_from,
            gerber_source_date_epoch=_readiness_gerber_epoch(),
            preflight=PreflightConfig(
                order_boards=quantity or PreflightConfig.order_boards,
                inventory_covered=inventory_covered or frozenset(),
            ),
        )
        with stdout_to_stderr_when(True):
            result = ManufacturingPackage(
                pcb_path=pcb,
                schematic_path=schematic,
                manufacturer=manufacturer,
                config=config,
            ).export(output_dir)
        if not result.success:
            return EngineRun(False, "Generic manufacturing export failed")
        archive = output_dir / "kicad_project.zip"
        sidecars = {pcb.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_dru")}
        with zipfile.ZipFile(archive, "a", zipfile.ZIP_DEFLATED) as zf:
            present = set(zf.namelist())
            (board_member,) = [Path(name) for name in present if name.endswith(".kicad_pcb")]
            for source in _project_dependencies(pcb, project_root or pcb.parent):
                if not source.is_relative_to(pcb.parent):
                    continue  # Collected later by _normalize_project_archive (#5813).
                if source in sidecars:
                    continue  # Already archived under the project identity's name.
                relative = (board_member.parent / source.relative_to(pcb.parent)).as_posix()
                if relative not in present:
                    zf.write(source, relative)
        return EngineRun(True)
    except Exception as exc:
        return EngineRun(False, f"Generic export failed: {exc}")


def _refill_and_save(pcb: Path) -> EngineRun:
    """Refill copper pours and persist them into *pcb*."""
    from .runner import run_refill_zones

    result = run_refill_zones(pcb)
    if not result.success:
        return EngineRun(ok=False, detail=result.stderr or "zone refill failed")
    return EngineRun(ok=True)


def _run_kicad_cli(args: Sequence[str], output: Path) -> EngineRun:
    """Invoke ``kicad-cli`` and require it to have produced *output*."""
    from .runner import find_kicad_cli

    binary = find_kicad_cli()
    if binary is None:
        return EngineRun(ok=False, detail="kicad-cli not found on PATH")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Issue #6724: an artefact left by an earlier run must not pass for this
    # run's output when kicad-cli fails or is killed.
    output.unlink(missing_ok=True)
    try:
        completed = subprocess.run(
            [str(binary), *args], capture_output=True, text=True, timeout=600, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return EngineRun(ok=False, detail=f"kicad-cli failed: {exc}")
    if completed.returncode != 0:
        # None of these invocations passes ``--exit-code-violations``, so a
        # non-zero status (a load failure, or a signal kill such as the OOM
        # killer, which may leave a truncated file) means no usable output.
        from kicad_tools.drc.geometric import describe_returncode

        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return EngineRun(
            ok=False,
            detail=describe_returncode(completed.returncode)
            + (f": {detail[-1]}" if detail else ""),
            returncode=completed.returncode,
        )
    if not output.is_file() or output.stat().st_size == 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return EngineRun(
            ok=False,
            detail=f"kicad-cli produced no {output.name}" + (f": {detail[-1]}" if detail else ""),
            returncode=completed.returncode,
        )
    return EngineRun(ok=True, returncode=completed.returncode)


def _export_schematic_pdf(schematic: Path, output: Path) -> EngineRun:
    return _run_kicad_cli(["sch", "export", "pdf", str(schematic), "--output", str(output)], output)


def _export_assembly_pdf(pcb: Path, layers: Sequence[str], output: Path) -> EngineRun:
    return _run_kicad_cli(
        [
            "pcb",
            "export",
            "pdf",
            str(pcb),
            "--layers",
            ",".join(layers),
            "--output",
            str(output),
        ],
        output,
    )


def _fill_areas(pcb: Path) -> dict[str, float]:
    """Per-copper-layer filled zone area (mm^2) persisted in *pcb*."""
    from kicad_tools.schema.pcb import PCB

    board = PCB.load(str(pcb))
    areas: dict[str, float] = {}
    for zone in board.zones:
        if zone.keepout is not None:
            continue
        for index, polygon in enumerate(zone.filled_polygons):
            layer = zone.filled_polygon_layer(index) or zone.layer
            areas[layer] = areas.get(layer, 0.0) + _polygon_area(polygon)
    return {layer: round(area, 6) for layer, area in sorted(areas.items())}


def _kicad_cli_version() -> str | None:
    """Return the installed ``kicad-cli`` version string, or ``None``."""
    from .runner import find_kicad_cli

    binary = find_kicad_cli()
    if binary is None:
        return None
    try:
        completed = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - defensive
        return None
    return (completed.stdout or completed.stderr or "").strip() or None


def _through_hole_refs(pcb: Path) -> set[str]:
    """Reference designators that require hand soldering (THT)."""
    from kicad_tools.export.pnp import is_through_hole_footprint
    from kicad_tools.schema.pcb import PCB

    board = PCB.load(str(pcb))
    return {
        fp.reference for fp in board.footprints if fp.reference and is_through_hole_footprint(fp)
    }


def _fab_excludes_tht(manufacturer: str) -> bool:
    """True when the fab family's CPL auto-excludes THT parts (hand-solder set).

    JLCPCB offers THT assembly (issue #7239), so this is False for it; the
    answer comes from the same set the export preflight consults, so the
    readiness gates cannot desync from the CPL that actually ships.
    """
    from kicad_tools.export.preflight import PreflightChecker

    return PreflightChecker.fab_excludes_tht(manufacturer)


def _net_metrics(pcb: Path) -> dict[str, Any]:
    """Routing-completion metrics for the emitted ``metrics`` block."""
    from kicad_tools.analysis.net_status import NetStatusAnalyzer
    from kicad_tools.schema.pcb import PCB

    board = PCB.load(str(pcb))
    result = NetStatusAnalyzer(board).analyze()
    return {"nets_routed_pct": round(float(result.connection_completion_percentage), 2)}


@dataclass
class Engines:
    """Injectable bundle of the engines the runner orchestrates.

    Every field defaults to the production implementation.  Tests replace
    individual callables to exercise the orchestration (gate ordering, verdict
    composition, refusal conditions) without KiCad on the host.
    """

    kct_check: Callable[[Path, str, Path, Sequence[str]], EngineRun] = _run_kct_check
    native_drc: Callable[[Path, Path], EngineRun] = _run_native_drc
    export: Callable[..., EngineRun] = _run_export
    refill: Callable[[Path], EngineRun] = _refill_and_save
    schematic_pdf: Callable[[Path, Path], EngineRun] = _export_schematic_pdf
    assembly_pdf: Callable[[Path, Sequence[str], Path], EngineRun] = _export_assembly_pdf
    fill_areas: Callable[[Path], dict[str, float]] = _fill_areas
    through_hole_refs: Callable[[Path], set[str]] = _through_hole_refs
    net_metrics: Callable[[Path], dict[str, Any]] = _net_metrics
    kicad_cli_version: Callable[[], str | None] = staticmethod(_kicad_cli_version)
    # Board-recipe hooks (Issue #6076).  A board's own release script uses these
    # to ship and check what the generic producer cannot express, without
    # bypassing any generic gate:
    #
    # * ``package_extras(options)`` runs after the export and drawings but
    #   BEFORE the README and the full-bundle manifest, so every file it adds to
    #   ``options.output_dir`` is listed and checksummed like any other.  It
    #   returns extra README lines (appended after the generic README).
    # * ``extra_checks(options)`` returns additional ``checks[]`` entries; a
    #   failed or not-run extra check blocks ``ready`` like a generic one.
    # * ``extra_inputs(options)`` returns further files whose bytes the verdict
    #   depends on (e.g. design sources); they are hashed into ``inputs``.
    package_extras: Callable[[ReadinessOptions], list[str]] | None = None
    extra_checks: Callable[[ReadinessOptions], list[CheckOutcome]] | None = None
    extra_inputs: Callable[[ReadinessOptions], list[Path]] | None = None


# ---------------------------------------------------------------------------
# Engine fingerprint (additive readiness-v1 field)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineFingerprint:
    """Identity of the *checker* that produced a report.

    A version string alone does not identify check semantics: local rule fixes
    (#5012, #5016–#5018) changed sign-off outcomes with no board edit while
    every report still said ``kicad-tools 0.20.0``.  Recording the commit, a
    digest of the working source when it is dirty, the native KiCad version and
    the resolved rule/profile identity lets a consumer tell "re-qualified under
    the current engine" from "historical evidence from an older engine".

    ``commit``/``dirty`` describe the **engine** and are only filled in from
    provenance that demonstrably belongs to it (:func:`_engine_provenance`); a
    wheel install omits ``commit`` rather than guessing.  ``source_digest`` is
    an independent concept — it is always available, and it, not ``commit``,
    is what separates two runs of the same revision.
    """

    kicad_tools_version: str
    commit: str | None = None
    dirty: bool = False
    source_digest: str | None = None
    kicad_cli_version: str | None = None
    manufacturer: str = ""
    rules_digest: str | None = None
    recipe: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kicad_tools_version": self.kicad_tools_version,
            "dirty": self.dirty,
            "manufacturer": self.manufacturer,
        }
        for key, value in (
            ("commit", self.commit),
            ("source_digest", self.source_digest),
            ("kicad_cli_version", self.kicad_cli_version),
            ("rules_digest", self.rules_digest),
            ("recipe", self.recipe),
        ):
            if value is not None:
                payload[key] = value
        return payload


#: PEP 610 records how a distribution was installed.  ``distribution()`` wants
#: the *distribution* name, which is not the import name.
_DISTRIBUTION_NAME = "kicad-tools"


def _direct_url_metadata() -> dict[str, Any] | None:
    """Return the installed distribution's PEP 610 ``direct_url.json``, if any.

    A wheel from an index has no such file; a ``pip install git+…`` VCS pin and
    an editable install both do.  Returns ``None`` whenever the payload is
    missing, unreadable or not a JSON object.
    """
    try:
        from importlib.metadata import PackageNotFoundError, distribution

        raw = distribution(_DISTRIBUTION_NAME).read_text("direct_url.json")
    except PackageNotFoundError:  # pragma: no cover - kct is always installed
        return None
    except (OSError, ValueError):  # pragma: no cover - defensive
        return None
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:  # pragma: no cover - defensive
        return None
    return payload if isinstance(payload, dict) else None


def _vcs_commit(direct_url: dict[str, Any] | None) -> str | None:
    """Commit recorded by a VCS install (``pip install git+…@<ref>``).

    This is the authoritative provenance when it exists: the installer wrote
    the exact commit it resolved, so no git checkout — and no guessing from the
    filesystem — is involved.
    """
    if not direct_url:
        return None
    vcs_info = direct_url.get("vcs_info")
    if not isinstance(vcs_info, dict):
        return None
    commit = vcs_info.get("commit_id")
    if not isinstance(commit, str):
        return None
    return commit.strip() or None


@lru_cache(maxsize=8)
def _owning_checkout(package_root: Path) -> Path | None:
    """Return the git checkout that actually *tracks* ``package_root``.

    Git's upward ``.git`` search answers for whatever repository happens to
    contain the directory it is asked about.  When kct is installed into a
    consumer repository's ``.venv``, that is the *consumer's* checkout — and
    recording its HEAD as the engine's commit is how a readiness report came to
    claim it was produced by an engine revision that never existed (#5812).

    A checkout therefore only counts as the engine's own source when
    ``git ls-files`` confirms it tracks the imported package.  An editable
    install or a run straight out of a clone passes; a venv sitting inside an
    unrelated repository does not.
    """
    probe = package_root / "__init__.py"
    if not probe.is_file():  # pragma: no cover - defensive
        return None
    try:
        toplevel = subprocess.run(
            ["git", "-C", str(package_root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if toplevel.returncode != 0:
            return None
        root = toplevel.stdout.strip()
        if not root:  # pragma: no cover - defensive
            return None
        tracked = subprocess.run(
            ["git", "-C", root, "ls-files", "--error-unmatch", "--", str(probe)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - defensive
        return None
    if tracked.returncode != 0:
        return None
    return Path(root)


def _engine_provenance_for(
    package_root: Path, *, direct_url: dict[str, Any] | None
) -> tuple[str | None, bool]:
    """Resolve ``(commit, dirty)`` for the *engine*, from trusted sources only.

    Two sources, in order:

    1. PEP 610 ``direct_url.json`` — a VCS pin names the exact installed
       commit and needs neither git nor a checkout on the host.
    2. The git checkout that tracks the imported package (:func:`_owning_checkout`).

    With neither available — an ordinary wheel install — the provenance is
    genuinely unknown, and ``commit`` is omitted from the report rather than
    borrowed from whichever repository happens to contain the venv (#5812).
    """
    commit = _vcs_commit(direct_url)
    if commit is not None:
        # An installed VCS pin is an immutable snapshot: there is no working
        # tree whose dirtiness could be observed.  ``source_digest`` remains the
        # field that distinguishes two runs of the same commit.
        return commit, False
    repo_root = _owning_checkout(package_root)
    if repo_root is None:
        return None, False
    return _git_describe(repo_root)


def _engine_provenance(package_root: Path) -> tuple[str | None, bool]:
    """:func:`_engine_provenance_for` against this interpreter's installation."""
    return _engine_provenance_for(package_root, direct_url=_direct_url_metadata())


@lru_cache(maxsize=8)
def _git_describe(repo_root: Path) -> tuple[str | None, bool]:
    """Return ``(commit, dirty)`` for a checkout already verified to own kct.

    Callers must go through :func:`_engine_provenance`; calling this on an
    arbitrary ancestor directory is the bug behind #5812.
    """
    try:
        head = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        status = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - defensive
        return None, False
    if head.returncode != 0:
        return None, False
    return head.stdout.strip() or None, bool(status.stdout.strip())


@lru_cache(maxsize=4)
def _source_digest(package_root: Path) -> str | None:
    """Digest every ``.py`` under the installed package, in sorted order.

    This is what makes a *dirty* engine distinguishable: two runs from the same
    commit but different working trees produce different digests.
    """
    if not package_root.is_dir():  # pragma: no cover - defensive
        return None
    digest = hashlib.sha256()
    for path in sorted(package_root.rglob("*.py")):
        digest.update(path.relative_to(package_root).as_posix().encode())
        try:
            digest.update(path.read_bytes())
        except OSError:  # pragma: no cover - defensive
            return None
    return digest.hexdigest()


def _rules_digest(paths: Iterable[Path]) -> str | None:
    """Digest the resolved rule/profile inputs in a stable order."""
    digest = hashlib.sha256()
    seen = False
    for path in sorted({p.resolve() for p in paths if p.is_file()}):
        digest.update(path.name.encode())
        digest.update(_sha256_file(path).encode())
        seen = True
    return digest.hexdigest() if seen else None


def build_fingerprint(
    manufacturer: str,
    rule_files: Iterable[Path],
    *,
    kicad_cli_version: str | None,
    recipe: str | None = None,
) -> EngineFingerprint:
    """Assemble the engine fingerprint recorded in the report."""
    import kicad_tools

    package_root = Path(kicad_tools.__file__).resolve().parent
    commit, dirty = _engine_provenance(package_root)
    return EngineFingerprint(
        kicad_tools_version=getattr(kicad_tools, "__version__", "unknown"),
        commit=commit,
        dirty=dirty,
        source_digest=_source_digest(package_root),
        kicad_cli_version=kicad_cli_version,
        manufacturer=manufacturer,
        rules_digest=_rules_digest(rule_files),
        recipe=recipe,
    )


# ---------------------------------------------------------------------------
# Options + results
# ---------------------------------------------------------------------------


@dataclass
class CheckOutcome:
    """One readiness-v1 ``checks[]`` entry plus the blockers it contributes."""

    name: str
    status: str
    detail: str
    evidence: str | None = None
    blockers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass
class ReadinessOptions:
    """Fully resolved inputs for one readiness run."""

    board_dir: Path
    pcb: Path
    schematic: Path | None
    project: Path | None
    manufacturer: str
    mode: str
    output_dir: Path
    evidence_dir: Path
    ack_warnings: frozenset[str] = frozenset()
    # Known open issues recorded on the board (Issue #7261): the board's
    # current list carried forward, plus ``--known-issue``, minus
    # ``--resolve-known-issue``.  Any ``defect`` keeps the board from ready.
    known_issues: tuple[dict[str, Any], ...] = ()
    include_tht: bool = False
    archive: bool = True
    net_class_map: Path | None = None
    hv_net_class: str = "HV"
    hv_min: float | None = None
    hv_standard: str | None = None
    hv_working_voltage: float | None = None
    hv_pollution_degree: int | None = None
    hv_material_group: str = "IIIa"
    # Voltage-map census mode (issue #8570): same engine/waivers as ``kct creepage``.
    hv_voltage_map: Path | None = None
    # Named installation states (Issue #10782): ``[[readiness.hv_state]]``
    # entries the project declares, each reviewed under its own voltage map.
    # Non-empty only with no ``hv_voltage_map``; the HV gate then audits every
    # state and passes only when all of them do.
    hv_states: tuple[DeclaredHvState, ...] = ()
    hv_waive_same_footprint: bool = False
    hv_waive_attach_zone: bool = False
    fill_tolerance_mm2: float = DEFAULT_FILL_TOLERANCE_MM2
    check_args: tuple[str, ...] = ()
    recipe: str | None = None
    operation: str = "verify"
    # Explicit project root (Issue #5813): an ancestor of ``board_dir`` that bounds
    # where out-of-board-directory dependencies (schematic hierarchy, sibling
    # symbol/footprint libraries) may be collected from.  ``None`` keeps the
    # historical boundary (``board_dir``).
    project_root: Path | None = None
    # Project-declared output root (Issue #10106): the directory a project-local
    # ``[readiness] output_root`` TOML declaration resolved to.  The bundle,
    # generated receipt, evidence and diagnostics publish under it (a sibling of
    # ``board_dir`` for a ``kicad/`` + ``output/`` project layout) instead of the
    # board-local tree.  ``None`` keeps the historical board-local destinations.
    output_root: Path | None = None
    # Timestamp recorded as ``checked_at`` (and as every native DRC report's
    # ``date``, Issue #6962).  ``None`` means "now", fixed once per run.
    checked_at: str | None = None
    # Copper cleanup step (Issue #8218): ``pcb dedupe`` runs on the candidate
    # before refill/check in ``generate``; ``verify`` only counts.  Skipping
    # needs ``--skip-cleanup`` and is recorded.  ``cleanup_record`` is filled
    # in by the run and rendered into README.txt / the report.
    skip_cleanup: bool = False
    cleanup_record: dict[str, Any] | None = None
    # Assembly-prep step (Issue #8532): ``generate`` runs ``pcb add-fiducials``
    # and ``pcb add-board-info`` on the candidate; ``verify`` never mutates.
    # Each opt-out is recorded (README.txt + report), never silent.
    skip_fiducials: bool = False
    skip_board_info: bool = False
    assembly_prep_record: dict[str, str] | None = None
    # Trace-quality acknowledgements (Issue #8633): ``rule_id -> reason``.
    ack_trace_quality: dict[str, str] = field(default_factory=dict)
    # Previous revision to diff warnings against (Issue #8664): a board file,
    # board directory or bundle.  ``baseline_record`` is filled in by Gate 4b.
    baseline: Path | None = None
    baseline_record: dict[str, Any] | None = None
    # Seed BOM whose verified LCSC numbers ``generate`` merges (Issue #8762),
    # the same merge as ``kct export --merge-lcsc-from``.
    merge_lcsc_from: Path | None = None
    # Order size and operator-inventory coverage for the ``bom_lcsc_stock`` gate
    # (Issue #8807).  ``None`` = flag not given: ``generate`` then uses the
    # default (5 boards, nothing covered) and ``verify`` keeps what the bundle
    # recorded.  Same semantics as ``kct export --boards`` /
    # ``kct submit-jlcpcb --inventory-covered``.
    quantity: int | None = None
    inventory_covered: frozenset[str] | None = None
    # The ``.kct`` spec resolved from the ORIGINAL board before staging (#8727);
    # the staged candidate cannot see a spec above ``board_dir``.
    bom_spec_file: Path | None = None
    bom_spec_error: str | None = None
    # In-project declaration that selected the implicit schematic, staged with its inputs.
    schematic_spec: Path | None = None
    schematic_implicit: bool = False
    # The ORIGINAL board directory the spec lookup started from (#8764); the
    # staged candidate's ``board_dir`` is a temp dir deleted when the run ends.
    bom_spec_searched: Path | None = None
    # Issue #9799 (#9795 phase 3): run the shared silk legalisation pass on
    # the staged candidate during ``generate``, after the pour refill and
    # before Gate 1 judges silk; the repaired bytes are what the checks,
    # plots and hashes then consume.  ``--no-silk-fix`` sets this False.
    silk_fix: bool = True
    # User-selected PCB before candidate preparation, for render receipt verification.
    source_pcb_bytes: bytes | None = field(default=None, repr=False)
    # Receipt and archive paths remain relative to the directory containing
    # the output declaration when an explicit --project-root narrows source access.
    declared_project_root: Path | None = None
    # The checker discovers implicit maps itself. Record a path only for an explicit selection.
    net_class_map_implicit: bool = False

    @property
    def root(self) -> Path:
        """The resolved containment boundary for collected dependencies."""
        return (self.project_root or self.board_dir).resolve()

    @property
    def project_base(self) -> Path:
        """Portable base for staging the project and naming its archive members."""
        return (self.declared_project_root or self.project_root or self.board_dir).resolve()

    @property
    def assembly(self) -> bool:
        return self.mode == "assembly"


def _input_base(options: ReadinessOptions) -> Path:
    """The directory readiness receipt paths are keyed against.

    Board-local runs (no declaration) key ``inputs`` against the board
    directory; a project-declared output root (Issue #10106) keys them against
    the declaring project, so board sources, sibling dependencies and the
    released artifacts under the output root share one portable base.
    """
    return options.project_base if options.output_root is not None else options.board_dir


def _report_path(options: ReadinessOptions) -> Path:
    """Where this run's generated receipt belongs (``readiness.json``)."""
    if options.output_root is not None:
        return options.output_root / _REPORT_NAME
    return options.board_dir / "output" / _REPORT_NAME


def readiness_layout(options: ReadinessOptions) -> ReadinessLayout | None:
    """The trusted receipt layout for a project-declared run (Issue #10106).

    ``None`` keeps :func:`read_readiness`'s board-local contract.
    """
    if options.output_root is None:
        return None
    return ReadinessLayout(report=_report_path(options), input_base=_input_base(options))


@dataclass
class ReadinessResult:
    """The emitted report plus where it was written."""

    report: dict[str, Any]
    report_path: Path
    exit_code: int
    baseline_record: dict[str, Any] | None = None

    @property
    def status(self) -> str:
        return str(self.report.get("status", STATUS_UNVERIFIED))


# ---------------------------------------------------------------------------
# Input resolution
# ---------------------------------------------------------------------------


def _find_pcb(board_dir: Path) -> Path | None:
    """Pick the canonical routed board under ``<board_dir>/output`` (or the dir)."""
    for root in (board_dir / "output", board_dir):
        if not root.is_dir():
            continue
        candidates = [
            p for p in sorted(root.glob("*.kicad_pcb")) if not p.name.endswith("-bak.kicad_pcb")
        ]
        routed = [p for p in candidates if p.name.endswith("_routed.kicad_pcb")]
        if routed:
            return routed[0]
        if candidates:
            return candidates[0]
    return None


def _find_project(pcb: Path) -> Path | None:
    """Prefer the PCB or original project stem, then an unpaired sibling project."""
    exact = pcb.with_suffix(".kicad_pro")
    if exact.is_file():
        return exact
    stem = pcb.stem.removesuffix("_routed")
    trimmed = pcb.parent / f"{stem}.kicad_pro"
    if trimmed.is_file():
        return trimmed
    # A differently named project can be shared. Projects paired with
    # other boards, including their routed copies, belong to those boards.
    available = [
        project
        for project in pcb.parent.glob("*.kicad_pro")
        if project.is_file()
        and not project.with_suffix(".kicad_pcb").is_file()
        and not project.with_name(f"{project.stem}_routed.kicad_pcb").is_file()
    ]
    return available[0] if len(available) == 1 else None


def resolve_options(args: argparse.Namespace) -> tuple[ReadinessOptions | None, str | None]:
    """Resolve CLI arguments into :class:`ReadinessOptions`.

    Returns ``(options, error)`` — exactly one is non-``None``.  Resolution
    refuses rather than guessing: an unknown fab tier, a missing board, or a
    board with no paired ``.kicad_pro`` are all refusals (tapeout "Refusal
    conditions"), because the sign-off tier would otherwise be untrustworthy.
    """
    from kicad_tools.manufacturers import get_all_manufacturer_names

    target = Path(args.board).resolve()
    if not target.exists():
        return None, f"board path not found: {target}"

    if target.is_dir():
        board_dir = target
        pcb = _find_pcb(board_dir)
        if pcb is None:
            return None, f"no .kicad_pcb found under {board_dir}"
    else:
        if target.suffix != ".kicad_pcb":
            return None, f"expected a .kicad_pcb file or board directory, got {target.name}"
        pcb = target
        board_dir = board_directory_for_pcb(target)

    # Project-declared output root (Issue #10106): resolve and validate the
    # declaration before anything is read or created, so an unsafe root refuses
    # here rather than mid-run.
    try:
        layout = declared_readiness_layout(pcb, board_dir)
    except ValueError as exc:
        return None, str(exc)
    output_root = layout.report.parent if layout is not None else None

    manufacturer = args.manufacturer or _discover_tier(board_dir, pcb, output_root=output_root)
    if manufacturer is None:
        return None, (
            "could not resolve a fabrication tier from the board recipe; "
            "pass --mfr explicitly (see `kct export --help` for the tier set)"
        )
    if manufacturer not in get_all_manufacturer_names():
        return None, f"unknown fabrication tier: {manufacturer}"

    project = _find_project(pcb)
    if project is None:
        return None, (
            f"{pcb.name} has no unambiguous paired .kicad_pro. "
            f"Place its intended project beside it as {pcb.with_suffix('.kicad_pro').name} "
            "so readiness can use its rules."
        )

    schematic: Path | None
    schematic_spec = None
    if args.schematic:
        schematic = Path(args.schematic).resolve()
    else:
        from kicad_tools.sync.discover import (
            SOURCE_PROJECT_KCT,
            project_spec_for_pcb,
            resolve_schematic_with_spec,
            unresolved_schematic_candidates,
        )

        spec = project_spec_for_pcb(pcb)
        schematic, source = resolve_schematic_with_spec(pcb, spec)
        if source == SOURCE_PROJECT_KCT and spec is not None:
            schematic_spec = spec.resolve()
        if schematic is None:
            candidates = unresolved_schematic_candidates(pcb)
            if len(candidates) > 1:
                names = ", ".join(path.name for path in candidates)
                return None, f"Multiple schematic candidates for {pcb.name}: {names}. Pass --sch."

    project_root: Path | None = None
    if getattr(args, "project_root", None):
        project_root = Path(args.project_root).resolve()
        if not project_root.is_dir():
            return None, f"--project-root is not a directory: {project_root}"
        if not (
            board_dir.resolve().is_relative_to(project_root)
            and pcb.resolve().is_relative_to(project_root)
        ):
            return None, f"--project-root {project_root} must contain the board {board_dir}"
    if layout is not None:
        # Use the intersection of the declaration and the requested source
        # boundary. An enclosing checkout cannot authorize sibling projects.
        if project_root is None or layout.input_base.is_relative_to(project_root):
            project_root = layout.input_base
        elif not layout.report.parent.is_relative_to(project_root):
            return None, (
                f"--project-root {project_root} must contain the declared output root {output_root}"
            )
    boundary = project_root or board_dir.resolve()
    if schematic_spec is not None and not schematic_spec.is_relative_to(boundary):
        if project_root is not None:
            return None, _outside_root_message(str(schematic_spec), "schematic declaration", True)
        schematic_spec = None  # Board-local receipts only track in-board declarations.
    if schematic is not None and not schematic.resolve().is_relative_to(boundary):
        return None, _outside_root_message(str(schematic), "schematic", project_root is not None)
    if schematic is not None and not schematic.is_file():
        return None, f"schematic not found: {schematic}"

    if output_root is not None:
        # Declared layout (Issue #10106): the bundle, receipts, evidence and
        # diagnostics publish under the project-declared output root.  An
        # explicit --output keeps its working-directory-relative interpretation
        # and must land inside the declared root.
        output_dir = Path(args.output).resolve() if args.output else output_root / "manufacturing"
        if args.output and not output_dir.is_relative_to(output_root):
            return None, (
                f"--output must be inside the declared output root {output_root}; got {output_dir}"
            )
        if output_dir.name != "manufacturing":
            return None, (
                "--output must be a directory named 'manufacturing' (the readiness gate "
                f"and tapeout-sign-off locate the bundle by that name); got {output_dir}"
            )
        evidence_dir = output_root / _EVIDENCE_DIRNAME
    else:
        output_dir = Path(args.output).resolve() if args.output else pcb.parent / "manufacturing"
        if args.output and not output_dir.is_relative_to(board_dir.resolve()):
            return (
                None,
                f"--output must be inside the board directory {board_dir}; got {output_dir}",
            )
        if args.output and output_dir.name != "manufacturing":
            return None, (
                "--output must be a directory named 'manufacturing' (the readiness gate "
                f"and tapeout-sign-off locate the bundle by that name); got {output_dir}"
            )
        evidence_dir = board_dir / "output" / _EVIDENCE_DIRNAME
        if not (board_dir / "output").is_dir():
            evidence_dir = board_dir / _EVIDENCE_DIRNAME

    vm_arg = getattr(args, "voltage_map", None)
    voltage_map = Path(vm_arg).resolve() if vm_arg else None
    if voltage_map is not None and not voltage_map.is_file():
        return None, f"--voltage-map file not found: {voltage_map}"
    if voltage_map is not None and not voltage_map.is_relative_to(boundary):
        return None, _outside_root_message(
            str(voltage_map), "voltage map", project_root is not None
        )

    # Issue #10782: named installation states declared in the project TOML.
    # They name every required map, so a --voltage-map beside them would be a
    # second, silently kept-or-dropped source: refuse the combination.
    from kicad_tools.config import ConfigError, find_readiness_hv_states

    try:
        declared = find_readiness_hv_states(pcb.parent)
    except ConfigError as exc:
        return None, str(exc)
    states: tuple[DeclaredHvState, ...] = ()
    if declared is not None:
        declared_states, declared_by = declared
        states = tuple(declared_states)
        if voltage_map is not None:
            return None, (
                f"--voltage-map cannot be combined with the [readiness] hv_state declarations in "
                f"{declared_by.name}; the declared states name every required map. Drop the flag "
                "or remove the declarations."
            )
        if args.hv_standard is None or args.hv_pollution_degree is None:
            return None, (
                "[readiness] hv_state declarations require --hv-standard and "
                "--hv-pollution-degree; the per-pair requirement is derived from an IEC table."
            )
        for state in states:
            if not state.voltage_map.is_file():
                return None, (
                    f"[readiness] hv_state '{state.name}' voltage map not found: {state.voltage_map}"
                )
            if not state.voltage_map.is_relative_to(boundary):
                return None, _outside_root_message(
                    str(state.voltage_map),
                    f"voltage map of hv_state '{state.name}'",
                    project_root is not None,
                )
    if (
        getattr(args, "hv_waive_same_footprint", False)
        or getattr(args, "hv_waive_attach_zone", False)
    ) and ((voltage_map is None and not states) or args.hv_standard is None):
        return None, (
            "--waive-same-footprint / --waive-attach-zone require --voltage-map and --hv-standard"
        )
    if voltage_map is not None and (args.hv_standard is None or args.hv_pollution_degree is None):
        return None, (
            "--voltage-map requires --hv-standard and --hv-pollution-degree; "
            "the per-pair requirement is derived from an IEC table."
        )
    net_class_map = (
        Path(args.net_class_map).resolve() if args.net_class_map else _find_net_class_map(pcb)
    )

    if net_class_map is not None:
        net_class_map = net_class_map.resolve()
        if not net_class_map.is_file():
            return None, f"net-class map not found: {net_class_map}"
        if not net_class_map.is_relative_to(boundary):
            return None, _outside_root_message(
                str(net_class_map), "net-class map", project_root is not None
            )

    ack = frozenset(rule.strip() for rule in (args.ack_warnings or "").split(",") if rule.strip())

    baseline: Path | None = None
    if getattr(args, "baseline", None):
        baseline = Path(args.baseline).resolve()
        if not baseline.exists():
            return None, f"--baseline path not found: {baseline}"

    merge_lcsc_from: Path | None = None
    if getattr(args, "merge_lcsc_from", None):
        if not args.generate:
            return (
                None,
                "--merge-lcsc-from only applies to --generate; --verify never rebuilds the BOM",
            )
        merge_lcsc_from = Path(args.merge_lcsc_from).resolve()
        if not merge_lcsc_from.is_file():
            return None, f"--merge-lcsc-from file not found: {merge_lcsc_from}"

    quantity = getattr(args, "quantity", None)
    if quantity is not None and quantity < 1:
        return None, f"--quantity must be a positive integer, got {quantity}"
    inventory_covered: frozenset[str] | None = None
    if getattr(args, "inventory_covered", None) is not None:
        from kicad_tools.export.preflight import parse_inventory_covered

        inventory_covered = parse_inventory_covered(args.inventory_covered)

    ack_trace: dict[str, str] = {}
    for item in getattr(args, "ack_trace_quality", None) or []:
        rule, _, reason = item.partition("=")
        if not rule.strip() or not reason.strip():
            return None, f"--ack-trace-quality needs RULE=REASON with a non-empty reason: {item!r}"
        ack_trace[rule.strip()] = reason.strip()

    checked_at = getattr(args, "checked_at", None)
    try:
        known_issues = _resolve_known_issues(board_dir, args, checked_at, output_root)
    except KnownIssueError as exc:
        return None, str(exc)

    return (
        ReadinessOptions(
            board_dir=board_dir,
            pcb=pcb,
            schematic=schematic,
            schematic_spec=schematic_spec,
            schematic_implicit=not args.schematic,
            project=project,
            manufacturer=manufacturer,
            mode="pcb_only" if args.pcb_only else "assembly",
            output_dir=output_dir,
            evidence_dir=evidence_dir,
            ack_warnings=ack,
            baseline=baseline,
            known_issues=tuple(known_issues),
            include_tht=bool(args.include_tht),
            archive=not args.no_archive,
            net_class_map=net_class_map,
            net_class_map_implicit=not args.net_class_map,
            hv_net_class=args.hv_net_class,
            hv_min=args.hv_min,
            hv_standard=args.hv_standard,
            hv_working_voltage=args.hv_working_voltage,
            hv_pollution_degree=args.hv_pollution_degree,
            hv_material_group=args.hv_material_group,
            hv_voltage_map=voltage_map,
            hv_states=states,
            hv_waive_same_footprint=bool(getattr(args, "hv_waive_same_footprint", False)),
            hv_waive_attach_zone=bool(getattr(args, "hv_waive_attach_zone", False)),
            fill_tolerance_mm2=float(args.fill_tolerance),
            operation="generate" if args.generate else "verify",
            project_root=project_root,
            output_root=output_root,
            declared_project_root=layout.input_base if layout is not None else None,
            checked_at=checked_at,
            skip_cleanup=bool(getattr(args, "skip_cleanup", False)),
            skip_fiducials=bool(getattr(args, "skip_fiducials", False)),
            skip_board_info=bool(getattr(args, "skip_board_info", False)),
            silk_fix=not bool(getattr(args, "no_silk_fix", False)),
            ack_trace_quality=ack_trace,
            merge_lcsc_from=merge_lcsc_from,
            quantity=quantity,
            inventory_covered=inventory_covered,
        ),
        None,
    )


def _resolve_known_issues(
    board_dir: Path,
    args: argparse.Namespace,
    checked_at: str | None,
    output_root: Path | None = None,
) -> list[dict[str, Any]]:
    """The board's recorded issues, updated by ``--known-issue`` / ``--resolve-known-issue``.

    Entries already recorded in ``output/readiness.json`` are carried forward:
    regenerating evidence must not silently drop a disclosure.  Only naming an
    issue in ``--resolve-known-issue`` removes it.  Offline and format-only.
    A project-declared output root keeps its receipt at the declared location
    (Issue #10106).
    """
    if checked_at:
        try:
            recorded = datetime.fromisoformat(checked_at.replace("Z", "+00:00")).date()
        except ValueError:
            raise KnownIssueError(f"--checked-at is not an ISO timestamp: {checked_at}") from None
    else:
        recorded = datetime.now(timezone.utc).date()
    added = [
        parse_known_issue(spec, recorded.isoformat())
        for spec in (getattr(args, "known_issue", None) or [])
    ]
    resolved: list[int] = []
    for value in getattr(args, "resolve_known_issue", None) or []:
        text = str(value).strip().lstrip("#")
        if not text.isdigit() or int(text) < 1:
            raise KnownIssueError(f"--resolve-known-issue {value!r}: expected an issue number")
        resolved.append(int(text))
    previous: list[dict[str, Any]] = []
    report = (
        output_root / _REPORT_NAME
        if output_root is not None
        else board_dir / "output" / _REPORT_NAME
    )
    if report.is_file():
        try:
            recorded_list = json.loads(report.read_text()).get("known_issues")
        except (OSError, ValueError, AttributeError):
            recorded_list = None
        try:
            previous = validate_known_issues(recorded_list)
        except KnownIssueError as exc:
            raise KnownIssueError(f"{report} records malformed known_issues: {exc}") from None
    return merge_known_issues(previous, added, resolved)


def _discover_tier(board_dir: Path, pcb: Path, output_root: Path | None = None) -> str | None:
    """Read the fab tier from the board's own recipe/manifest, never a default."""
    manifests = [pcb.parent / "manufacturing" / "manifest.json"]
    if output_root is not None:
        manifests.append(output_root / "manufacturing" / "manifest.json")
    for manifest in manifests:
        tier = _read_json(manifest).get("manufacturer")
        if isinstance(tier, str) and tier:
            return tier
    spec = board_dir / "project.kct"
    if spec.is_file():
        try:
            from kicad_tools.spec import load_spec

            requirements = load_spec(spec).requirements
        except Exception:
            return None
        manufacturing = requirements.manufacturing if requirements is not None else None
        fab = manufacturing.target_fab if manufacturing is not None else None
        if isinstance(fab, str) and fab:
            return fab
    return None


def _find_net_class_map(pcb: Path) -> Path | None:
    from kicad_tools.sidecars import first_existing_net_class_map_sidecar

    # Issue #8156: ``kct route`` writes ``<stem>.net_class_map.json``; the
    # shared helper probes the stem-keyed name before the legacy bare one.
    for directory in (pcb.parent, pcb.parent / "output", pcb.parent.parent / "output"):
        found = first_existing_net_class_map_sidecar([directory], pcb.stem)
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def _fill_measurements(pcb: Path, engines: Engines) -> dict[str, float]:
    """Reject malformed measurements instead of treating unknown copper as equal."""
    areas = engines.fill_areas(pcb)
    if not isinstance(areas, dict):
        raise ValueError("fill areas must be a layer-to-area object")
    for layer, area in areas.items():
        if (
            not isinstance(layer, str)
            or not layer.endswith(".Cu")
            or isinstance(area, bool)
            or not isinstance(area, (int, float))
            or not math.isfinite(area)
            or area < 0
        ):
            raise ValueError(f"invalid filled-copper measurement for {layer!r}")
    return areas


def _copy_fill_context(
    pcb: Path, destination: Path, project: Path | None = None, *, project_root: Path | None = None
) -> tuple[Path, dict[str, Path]]:
    """Stage native sidecars under the PCB stem and retain their source paths."""
    from kicad_tools.sidecars import resolve_project_rules

    # Standalone board producers can also have a routed PCB and its original
    # project's sidecars. Readiness supplies the project it already selected.
    rule_board = pcb
    if (
        project is None
        and pcb.stem.endswith("_routed")
        and not pcb.with_suffix(".kicad_pro").is_file()
    ):
        rule_board = pcb.with_stem(pcb.stem.removesuffix("_routed"))
    sidecars = {
        pcb.with_suffix(source.suffix).name: source
        for source in resolve_project_rules(rule_board, project, allow_default=True)
    }
    pcb_rule = pcb.with_suffix(".kicad_dru")
    if pcb_rule.is_file():
        sidecars[pcb_rule.name] = pcb_rule
    board_dir = pcb.parent.resolve()
    libraries = _project_libraries(
        board_dir, (project_root or board_dir).resolve(), project_root is not None
    )
    # Keep table URIs and board bytes intact. Only a shared library above the
    # PCB directory needs a deeper board path inside the private snapshot.
    common = Path(os.path.commonpath([board_dir, *libraries]))
    staged_dir = destination / board_dir.relative_to(common)
    staged_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pcb, staged_dir / pcb.name)
    for native_name, source in sidecars.items():
        shutil.copy2(source, staged_dir / native_name)
    for source in libraries:
        target = destination / source.relative_to(common)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return staged_dir / pcb.name, sidecars


@dataclass(frozen=True)
class FillComparison:
    """Saved copper measured against an independent native refill (Issue #7356)."""

    saved_areas: dict[str, float]
    refilled_areas: dict[str, float]
    deltas: dict[str, float]
    #: Layers present on one side only (the copper inventory changed).
    missing_layers: list[str]
    #: Layers whose delta exceeds the tolerance.
    divergent: dict[str, float]

    @property
    def diverges(self) -> bool:
        return bool(self.divergent or self.missing_layers)

    def describe(self) -> str:
        detail = ", ".join(f"{k} {v:.6f} mm^2" for k, v in self.divergent.items())
        if self.missing_layers:
            detail += f"; changed layer inventory: {', '.join(self.missing_layers)}"
        return detail


class FillRefillUnavailable(RuntimeError):
    """The independent refill did not run, so nothing was compared."""

    def __init__(self, detail: str, returncode: int | None = None):
        super().__init__(detail)
        self.detail = detail
        self.returncode = returncode


def compare_fill_areas(
    saved: dict[str, float],
    refilled: dict[str, float],
    tolerance: float = DEFAULT_FILL_TOLERANCE_MM2,
) -> FillComparison:
    """The one saved-vs-refilled verdict rule (pure; no I/O)."""
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("fill tolerance must be finite and nonnegative")
    deltas = {
        layer: abs(saved.get(layer, 0.0) - refilled.get(layer, 0.0))
        for layer in sorted(set(saved) | set(refilled))
    }
    return FillComparison(
        saved_areas=saved,
        refilled_areas=refilled,
        deltas=deltas,
        missing_layers=sorted(set(saved) ^ set(refilled)),
        divergent={
            k: v
            for k, v in deltas.items()
            if v > tolerance and not math.isclose(v, tolerance, rel_tol=1e-12, abs_tol=0.0)
        },
    )


def saved_vs_refilled(
    pcb: Path,
    tolerance: float = DEFAULT_FILL_TOLERANCE_MM2,
    *,
    engines: Engines | None = None,
    project: Path | None = None,
    project_root: Path | None = None,
    snapshot_dir: Path | None = None,
    evidence: dict[str, Any] | None = None,
    label: Callable[[Path], str] = str,
) -> FillComparison:
    """Compare *pcb*'s saved copper with an independent native refill of a copy.

    *pcb* is never modified. With *project*, both copies use that project's
    settings and its rules, with a PCB-specific rule file taking precedence.
    With *snapshot_dir* the saved and refilled
    copies (and their native context) are kept there as ``fill-saved/`` and
    ``fill-refilled/``; otherwise a temporary directory is used.  *evidence*,
    when given, is filled in step by step (paths rendered through *label*) so a
    caller keeps the partial record if a later step raises.

    Raises ``FillRefillUnavailable`` when the refill did not run and
    ``ValueError`` for a malformed tolerance or measurement; callers must treat
    either as a refusal, never as agreement.
    """
    engines = engines or Engines()
    evidence = evidence if evidence is not None else {}
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("fill tolerance must be finite and nonnegative")
    with tempfile.TemporaryDirectory(prefix="saved-vs-refilled-") as tmp:
        root = snapshot_dir if snapshot_dir is not None else Path(tmp)
        # Clear only this check's diagnostic snapshots, never release content.
        for name in ("fill-saved", "fill-refilled"):
            if (root / name).exists():
                shutil.rmtree(root / name)
        saved_root = root / "fill-saved"
        refilled_root = root / "fill-refilled"
        saved, sources = _copy_fill_context(pcb, saved_root, project, project_root=project_root)
        shutil.copytree(saved_root, refilled_root)
        refilled = refilled_root / saved.relative_to(saved_root)
        evidence.update(saved_pcb=label(saved), refilled_pcb=label(refilled))
        saved_areas = _fill_measurements(saved, engines)
        evidence.update(
            {
                "saved_sha256": _sha256_file(saved),
                "saved_areas_mm2": saved_areas,
                "rule_sources": {name: label(source) for name, source in sources.items()},
                "context_sha256": {
                    path.relative_to(saved_root).as_posix(): _sha256_file(path)
                    for path in sorted(saved_root.rglob("*"))
                    if path.is_file() and not _is_transient_local(path.relative_to(saved_root))
                },
            }
        )
        run = engines.refill(refilled)
        evidence["refill_returncode"] = run.returncode
        if not run.ok or run.returncode != 0:
            raise FillRefillUnavailable(run.detail, run.returncode)
        refilled_areas = _fill_measurements(refilled, engines)
        result = compare_fill_areas(saved_areas, refilled_areas, tolerance)
        evidence.update(
            {
                "refilled_sha256": _sha256_file(refilled),
                "refilled_areas_mm2": refilled_areas,
                "deltas_mm2": result.deltas,
                "changed_layer_inventory": result.missing_layers,
            }
        )
        return result


def require_saved_fill_matches_refill(
    pcb: Path, tolerance: float = DEFAULT_FILL_TOLERANCE_MM2, *, engines: Engines | None = None
) -> FillComparison:
    """``saved_vs_refilled`` that raises ``RuntimeError`` on any divergence.

    The refusal every board producer script shares: a fill that does not
    reproduce under an independent refill must not be published (Issue #7337).
    """
    result = saved_vs_refilled(pcb, tolerance, engines=engines)
    if result.diverges:
        raise RuntimeError(f"saved copper differs from an independent refill: {result.describe()}")
    return result


def _gate_refill(
    options: ReadinessOptions, engines: Engines, *, evidence: dict[str, Any] | None = None
) -> CheckOutcome:
    """Measure saved copper against an independent native refill without publishing it.

    Both snapshots and their native context remain available as evidence. Area
    agreement is only a refill-stability measurement, never connectivity proof.
    Generation must prepare its candidate before invoking this verification gate.
    """
    evidence_path = options.evidence_dir / "fill-consistency.json"
    evidence_rel = _rel(options, evidence_path)
    options.evidence_dir.mkdir(parents=True, exist_ok=True)
    evidence = {} if evidence is None else evidence
    evidence.update(engine=engines.kicad_cli_version(), tolerance_mm2=options.fill_tolerance_mm2)
    try:
        result = saved_vs_refilled(
            options.pcb,
            options.fill_tolerance_mm2,
            engines=engines,
            project=options.project,
            project_root=options.root,
            snapshot_dir=options.evidence_dir,
            evidence=evidence,
            label=lambda path: _rel(options, path),
        )
        if result.diverges:
            detail = result.describe()
            return CheckOutcome(
                name="zone_fill",
                status=FAILED,
                evidence=evidence_rel,
                detail=f"Saved copper differs from an independent refill: {detail}",
                blockers=[f"Saved-vs-refilled copper diverges ({detail})."],
            )
        return CheckOutcome(
            name="zone_fill",
            status=PASSED,
            evidence=evidence_rel,
            detail=f"Saved copper area agrees with an independent refill on {len(result.deltas)} layer(s).",
        )
    except FillRefillUnavailable as exc:
        evidence["error"] = exc.detail
        return CheckOutcome(
            name="zone_fill",
            status=NOT_RUN,
            evidence=evidence_rel,
            detail=f"Independent zone refill did not run: {exc.detail}",
            blockers=[f"Independent zone refill unavailable ({exc.detail})."],
        )
    except Exception as exc:
        evidence["error"] = str(exc)
        return CheckOutcome(
            name="zone_fill",
            status=FAILED,
            evidence=evidence_rel,
            detail=f"Independent fill comparison failed: {exc}",
            blockers=[f"Saved/refilled copper could not be measured: {exc}"],
        )
    finally:
        _remove_fill_local_settings(options.evidence_dir)
        evidence_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


def _warning_counts(report: dict) -> dict[str, int]:
    """Group ``violations[]`` by ``rule_id``, warnings only (tapeout Gate 4b)."""
    counts: dict[str, int] = {}
    for violation in report.get("violations", []):
        if not isinstance(violation, dict) or violation.get("severity") != "warning":
            continue
        rule = str(violation.get("rule_id") or "unknown")
        counts[rule] = counts.get(rule, 0) + 1
    return dict(sorted(counts.items()))


def _format_warning_table(counts: dict[str, int]) -> str:
    if not counts:
        return "none"
    return ", ".join(f"{rule}={count}" for rule, count in counts.items())


def _violation_error_key(violation: dict) -> tuple[Any, ...] | None:
    """``(rule, x_mm, y_mm)`` or ``(rule, item)`` for an error violation, else ``None``.

    A violation with a board location is keyed by it.  One with none (a
    ``netclass_*`` rule) is keyed by its single named item; anything else has
    no usable identity.
    """
    rule = str(violation.get("rule_id") or "unknown")
    location = violation.get("location")
    if isinstance(location, (list, tuple)) and len(location) == 2:
        if all(type(c) in (int, float) and math.isfinite(c) for c in location):
            identity = error_identity(rule, location[0], location[1])
            return (identity["rule"], identity["at"][0], identity["at"][1])
        return None
    items = violation.get("items")
    if location is None and isinstance(items, list) and len(items) == 1:
        if isinstance(items[0], str) and items[0] and items[0] == items[0].strip():
            return (rule, items[0])
    return None


def _describe_error_key(key: tuple[Any, ...]) -> str:
    if len(key) == 2:
        return f"{key[0]} on {key[1]}"
    return f"{key[0]} at {key[1]:.2f}/{key[2]:.2f}"


def _unaccepted_errors(report: dict, allowance: dict[tuple[Any, ...], int]) -> list[str] | None:
    """Error identities that differ from the recorded allowance, or ``None``.

    The report's error violations are matched against the listed identities as
    a set (Issue #7355).  ``None`` means "no exact waiver applies": either
    there is no allowance, or the report's errors cannot be fully attributed
    (the summary count disagrees with the listed violations).  ``[]`` is an
    exact match; otherwise each entry names an unlisted error, a repeated
    identity, an error with no usable location, or a stale listed identity.
    """
    if not allowance:
        return None
    errors = [
        v
        for v in report.get("violations", [])
        if isinstance(v, dict) and v.get("severity") == "error"
    ]
    raw_summary = report.get("summary")
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    if len(errors) != int(summary.get("errors", 0) or 0):
        return None
    problems: list[str] = []
    seen: set[tuple[Any, ...]] = set()
    for violation in errors:
        key = _violation_error_key(violation)
        if key is None:
            problems.append(f"{violation.get('rule_id') or 'unknown'} (no usable location)")
            continue
        if key not in allowance:
            problems.append(f"{_describe_error_key(key)} (not recorded)")
        elif key in seen:
            problems.append(f"{_describe_error_key(key)} (repeated)")
        seen.add(key)
    problems.extend(
        f"{_describe_error_key(k)} (recorded for #{allowance[k]}, no longer fires)"
        for k in sorted(set(allowance) - seen, key=lambda k: (len(k), *map(str, k)))
    )
    return problems


def _blocking_unknown_coverage(report: dict) -> list[str]:
    """``name (reason)`` for each blocking category ``kct check`` marked unknown."""
    coverage = report.get("coverage")
    if not isinstance(coverage, dict):
        return []
    from kicad_tools.validate.coverage import blocking_unknowns

    return [
        f"{name} ({(coverage.get(name) or {}).get('reason')})"
        for name in blocking_unknowns(coverage)
    ]


def _gate_kct_check(
    options: ReadinessOptions,
    engines: Engines,
    pre_cleanup: Path | None = None,
    post_cleanup: Path | None = None,
) -> tuple[CheckOutcome, dict]:
    """Gate 1 — ``kct check`` at the resolved fab tier.

    Issue #8826: a non-passing outcome names the exact ``kct check`` invocation
    used, so a mismatch with a hand-run ``kct check`` (e.g. ``--copper``) is
    diagnosable.

    Issue #9747: with the boards from either side of the cleanup steps
    (``pre_cleanup``/``post_cleanup``, staged by the candidate run), a
    non-passing outcome also says when a blocking finding was introduced by
    ``copper_cleanup`` itself -- absent from the committed board, present
    right after the cleanup and still blocking here -- and points at
    ``--skip-cleanup``.  No new gate: only the blocker message changes.
    """
    invocation_args = ["--mfr", options.manufacturer]
    invocation_args.extend(_current_board_check_args(options, relative_to=options.project_base))
    invocation = f"kct check <pcb> {shlex.join(invocation_args)}"
    outcome, report = _gate_kct_check_run(options, engines)
    if outcome.status == FAILED and pre_cleanup is not None and post_cleanup is not None:
        introduced = _cleanup_introduced_errors(options, engines, pre_cleanup, post_cleanup, report)
        if introduced:
            shown = ", ".join(introduced[:3]) + (", ..." if len(introduced) > 3 else "")
            note = (
                " [introduced by the copper_cleanup step (dedupe/redundant-copper/"
                f"prune/optimize-traces), absent from the committed board: {shown}; "
                "re-run with --skip-cleanup to keep the committed copper]"
            )
            outcome.detail += note
            outcome.blockers = [b + note for b in outcome.blockers]
    if outcome.status != PASSED:
        note = f" [invocation: {invocation}]"
        outcome.detail += note
        outcome.blockers = [b + note for b in outcome.blockers]
    return outcome, report


def _error_keys(report: dict) -> set[tuple[Any, ...]] | None:
    """Error-violation identities of a ``kct check`` report.

    ``None`` when any error lacks a usable identity: the caller then skips
    finding-level comparison rather than comparing a partial set.
    """
    keys: set[tuple[Any, ...]] = set()
    for violation in report.get("violations", []):
        if not isinstance(violation, dict) or violation.get("severity") != "error":
            continue
        key = _violation_error_key(violation)
        if key is None:
            return None
        keys.add(key)
    return keys


def _cleanup_introduced_errors(
    options: ReadinessOptions,
    engines: Engines,
    pre_cleanup: Path,
    post_cleanup: Path,
    gate_report: dict,
) -> list[str] | None:
    """Error findings Gate 1 blocks on that the cleanup steps introduced (#9747).

    A finding counts only when the comparison isolates it: absent from the
    board as staged (``pre_cleanup``), present right after the cleanup steps
    (``post_cleanup``, before assembly prep and refill) and still present in
    the gate's own report -- so pre-existing findings and findings from
    assembly prep or refill are never blamed on the cleanup.  The snapshot
    checks run with the same current-paths resolution Gate 1 used.  ``None``
    means the comparison could not run (a snapshot check failed or a report
    had unidentifiable errors); attribution is then skipped, never guessed.
    """
    extra = _current_board_check_args(options)
    has_current_paths_flag = any(
        token == "--current-paths"
        or token.startswith("--current-paths=")
        or token == "--no-current-paths"
        for token in options.check_args
    )
    if not has_current_paths_flag:
        resolved = _cleanup_current_paths_sidecar(options)
        extra += (
            ["--current-paths", str(resolved)] if resolved is not None else ["--no-current-paths"]
        )
    keys: dict[str, set[tuple[Any, ...]] | None] = {}
    with tempfile.TemporaryDirectory(prefix="kct-cleanup-attribution-") as tmp:
        for label, board in (("pre", pre_cleanup), ("post", post_cleanup)):
            report_path = Path(tmp) / f"kct-check-{label}.json"
            run = engines.kct_check(board, options.manufacturer, report_path, extra)
            if not run.ok or not report_path.is_file():
                logger.warning(
                    "copper_cleanup attribution skipped: %s-cleanup check failed: %s",
                    label,
                    run.detail,
                )
                return None
            keys[label] = _error_keys(_read_json(report_path))
            if keys[label] is None:
                return None
    gate_keys = _error_keys(gate_report)
    if gate_keys is None:
        return None
    assert keys["pre"] is not None and keys["post"] is not None
    introduced = keys["post"] - keys["pre"]
    return [
        _describe_error_key(key)
        for key in sorted(introduced, key=lambda k: (len(k), *map(str, k)))
        if key in gate_keys
    ]


def _current_board_check_args(
    options: ReadinessOptions, *, relative_to: Path | None = None
) -> list[str]:
    """Use staged paths for checking and project-relative paths for the recorded invocation."""
    extra = list(options.check_args)
    if relative_to is not None:
        extra = list(_map_explicit_current_paths(extra, lambda path: path.relative_to(relative_to)))
    for flag, path in (
        ("--schematic", options.schematic),
        ("--net-class-map", None if options.net_class_map_implicit else options.net_class_map),
    ):
        if path is not None:
            value = (
                path.relative_to(relative_to).as_posix() if relative_to is not None else str(path)
            )
            extra.extend([flag, value])
    return extra


def _gate_kct_check_run(options: ReadinessOptions, engines: Engines) -> tuple[CheckOutcome, dict]:
    report_path = options.evidence_dir / "kct-check.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    run = engines.kct_check(
        options.pcb, options.manufacturer, report_path, _current_board_check_args(options)
    )
    evidence_rel = _rel(options, report_path)
    if not run.ok:
        return (
            CheckOutcome(
                name="kct_check",
                status=NOT_RUN,
                detail=f"kct check did not produce a report: {run.detail}",
                blockers=[f"kct check could not run ({run.detail})."],
            ),
            {},
        )
    report = _read_json(report_path)
    from .check_cmd import portable_report_path

    meta = report.get("meta_checks", {}) if isinstance(report.get("meta_checks"), dict) else {}
    schematic = meta.get("schematic")
    changed = False
    # kct check can abbreviate the schematic to a basename. Preserve the explicit
    # selection in the same portable coordinates the release uses for its sources.
    if (
        options.schematic is not None
        and isinstance(schematic, dict)
        and schematic.get("source") == "--schematic"
        and schematic.get("path") == portable_report_path(options.schematic)
    ):
        schematic["path"] = options.schematic.relative_to(options.project_base).as_posix()
        changed = True
    # Record the checked board board-relative: an absolute path would leak the
    # throw-away candidate directory into hash-bound evidence, so identical
    # inputs would never reproduce identical bytes (Issue #6076).
    # Since #6532 ``kct check`` itself writes a cwd-relative path (or the bare
    # filename when the board is outside the cwd), so a relative value is
    # resolved against the cwd -- or, as a bare name, matched against the PCB
    # this gate just checked -- before being made board-relative.
    checked = report.get("file")
    if isinstance(checked, str) and checked:
        checked_path = Path(checked)
        if not checked_path.is_absolute():
            in_cwd = Path.cwd() / checked_path
            if in_cwd.exists():
                checked_path = in_cwd
            elif checked_path.name == options.pcb.name:
                checked_path = options.pcb
        try:
            board_rel = _rel(options, checked_path) if checked_path.is_absolute() else None
        except (ValueError, OSError):
            board_rel = None
        if board_rel is not None and board_rel != checked:
            report["file"] = board_rel
            changed = True
    if changed:
        report_path.write_text(json.dumps(report, indent=2) + "\n")
    return judge_kct_check_report(report, options.known_issues, evidence_rel=evidence_rel), report


def judge_kct_check_report(
    report: dict, known_issues: Sequence[dict[str, Any]] = (), *, evidence_rel: str | None = None
) -> CheckOutcome:
    """The ``kct_check`` gate's verdict on one ``kct check`` JSON report (Issue #10662).

    Pure: every input of the verdict is in *report* and *known_issues*, so a
    committed board's producer (``scripts/boards/refresh_readiness.py``) judges
    the generic-tier report exactly as ``kct readiness --verify`` does here --
    same allowance, same wording -- and the two cannot disagree on one board.
    """
    summary = report.get("summary", {}) if isinstance(report.get("summary"), dict) else {}
    errors = int(summary.get("errors", 0) or 0)
    meta = report.get("meta_checks", {}) if isinstance(report.get("meta_checks"), dict) else {}
    counts = _warning_counts(report)
    table = _format_warning_table(counts)

    # The rolled-up ``overall`` cannot be used directly, for two reasons that
    # belong to *this* runner rather than to ``kct check``:
    #
    # * ``manifest`` is NOT RUN on a first sign-off because the bundle this
    #    command is about to produce does not exist yet.  Deferring it is safe
    #    only because the ``artifacts`` gate below re-verifies the manifest
    #    *and* the archived source provenance — strictly more than the
    #    sub-check would have.
    # * ``lvs`` has its own dedicated gate, which additionally rejects a
    #   vacuous comparison (#4006) that the sub-check reports as PASSED.
    gating = {
        name: str((meta.get(name) or {}).get("status", "NOT RUN"))
        for name in ("drc", "erc")
        if isinstance(meta.get(name), dict)
    }
    failed = sorted(name for name, status in gating.items() if status == "FAILED")
    not_run = sorted(name for name, status in gating.items() if status == "NOT RUN")
    deferred = " Manifest verification is deferred to the artifacts gate."

    # Issue #7355: an ``exception`` known issue may account for an exact set of
    # errors (an approved deviation the generic tier cannot model).  Only an
    # exact match waives them -- and the FAILED drc/erc roll-up they cause.
    allowance = known_error_allowance(known_issues)
    mismatch = _unaccepted_errors(report, allowance)
    waived_errors = 0
    if errors and mismatch == [] and not not_run:
        waived_errors, errors = errors, 0
        # The listed violations are ``kct check``'s own DRC findings, so the
        # allowance accounts for the DRC roll-up only; a FAILED ERC (or any
        # other sub-check) stays blocking.
        failed = [name for name in failed if name != "drc"]
    elif mismatch:  # also a stale allowance naming a rule that no longer fires
        table_err = "; ".join(mismatch)
        return CheckOutcome(
            name="kct_check",
            status=FAILED,
            detail=(
                f"{errors} electrical/manufacturing error(s) do not match the recorded "
                f"exception identities: {table_err}; warning counts: {table}."
            ),
            evidence=evidence_rel,
            blockers=[f"kct check reports {errors} error(s); unaccepted error(s): {table_err}."],
        )

    if errors or failed:
        named = ", ".join(failed) or "none"
        return CheckOutcome(
            name="kct_check",
            status=FAILED,
            detail=(
                f"{errors} electrical/manufacturing error(s); failed sub-checks: "
                f"{named}; warning counts: {table}."
            ),
            evidence=evidence_rel,
            blockers=[f"kct check reports {errors} error(s); failed sub-checks: {named}."],
        )
    if not_run:
        named = ", ".join(not_run)
        return CheckOutcome(
            name="kct_check",
            status=NOT_RUN,
            detail=f"Sub-checks did not run: {named}; warning counts: {table}.",
            evidence=evidence_rel,
            blockers=[f"kct check sub-check(s) did not run: {named}."],
        )
    # Issue #5946: "unknown is not pass".  A blocking check category that
    # could not evaluate this board (missing input, absent zone fills, an
    # unreadable sidecar) reported zero findings without having looked, so
    # sign-off is refused until the input is supplied.  A report without a
    # ``coverage`` map predates #5946 and is not gated on coverage.
    # Issue #5946: a stale evidence-bound waiver means reviewed geometry
    # changed under an accepted finding; it must be re-reviewed, never
    # carried into a sign-off as accepted risk.
    stale = int(summary.get("stale_waivers", 0) or 0)
    if stale:
        return CheckOutcome(
            name="kct_check",
            status=FAILED,
            detail=(
                f"{stale} stale evidence-bound waiver(s): the evidence under a "
                f"reviewed finding changed; warning counts: {table}."
            ),
            evidence=evidence_rel,
            blockers=[
                f"kct check reports {stale} stale waiver(s); re-review the "
                "findings and re-waive them (kct check --waive) only if still intentional."
            ],
        )
    unknown = _blocking_unknown_coverage(report)
    if unknown:
        named = "; ".join(unknown)
        return CheckOutcome(
            name="kct_check",
            status=NOT_RUN,
            detail=(
                f"0 errors, but blocking check(s) could not evaluate the board: "
                f"{named}; warning counts: {table}."
            ),
            evidence=evidence_rel,
            blockers=[
                "kct check coverage is unknown for blocking check(s) "
                f"({named}); unknown is not pass -- supply the missing input."
            ],
        )
    return CheckOutcome(
        name="kct_check",
        status=PASSED,
        detail=(
            (
                "0 electrical/manufacturing errors; DRC and ERC sub-checks passed; "
                if not waived_errors
                else f"{waived_errors} error(s) accepted exactly by the recorded exception "
                "allowance; no other errors; "
            )
            + f"warning counts: {table}.{deferred}"
        ),
        evidence=evidence_rel,
    )


def _normalize_report_date(raw: Path, options: ReadinessOptions) -> None:
    """Stamp a raw kicad-cli report with the run's ``checked_at`` (Issue #6962).

    kicad-cli writes its wall-clock time; the run's own timestamp makes two runs
    with the same ``--checked-at`` byte-identical.
    """
    data = _read_json(raw)
    if "date" not in data or options.checked_at is None:
        return
    raw.write_text(
        json.dumps(
            canonical_drc_report(data, date=options.checked_at), indent=4, ensure_ascii=False
        )
        + "\n"
    )


def _gate_native_drc(options: ReadinessOptions, engines: Engines) -> tuple[CheckOutcome, dict]:
    """Gate 2 — the mandatory independent native check of saved candidate copper."""
    report_path = options.evidence_dir / "native-drc.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    # Issue #7277: ``build_report`` stamps every native-drc*.json present in
    # the evidence dir into ``report_sources`` as produced from this PCB.
    # Clear both before the run so a report left by an earlier run (e.g. one
    # whose native DRC did not execute this time) is never stamped with the
    # current PCB hash -- only what this engine run wrote survives.
    report_path.unlink(missing_ok=True)
    report_path.with_name(report_path.stem + "-raw.json").unlink(missing_ok=True)
    run = engines.native_drc(options.pcb, report_path)
    _normalize_report_date(report_path.with_name(report_path.stem + "-raw.json"), options)
    evidence_rel = _rel(options, report_path)
    payload = _read_json(report_path)
    if not run.ok or not payload.get("ran"):
        detail = run.detail or str(payload.get("note") or "native DRC did not run")
        return (
            CheckOutcome(
                name="native_drc",
                status=NOT_RUN,
                detail=f"Independent native DRC did not run: {detail}",
                evidence=evidence_rel if report_path.is_file() else None,
                blockers=[
                    "Independent native DRC on saved copper "
                    f"could not run ({detail}); this is a hard blocker, not a pass."
                ],
            ),
            payload,
        )
    errors = int(payload.get("error_count") or 0)
    by_type = payload.get("by_type") if isinstance(payload.get("by_type"), dict) else {}
    warn_table = _format_warning_table({k: int(v) for k, v in (by_type or {}).items()})
    if errors:
        return (
            CheckOutcome(
                name="native_drc",
                status=FAILED,
                detail=f"{errors} error-level finding(s) on saved copper: {warn_table}.",
                evidence=evidence_rel,
                blockers=[f"Native DRC reports {errors} error-level finding(s)."],
            ),
            payload,
        )
    return (
        CheckOutcome(
            name="native_drc",
            status=PASSED,
            detail="0 error-level findings on saved copper.",
            evidence=evidence_rel,
        ),
        payload,
    )


def _gate_dru_loaded(options: ReadinessOptions, native_report: dict) -> CheckOutcome | None:
    """Flag a ``.kicad_dru`` that KiCad evidently never loaded (Issue #8039).

    KiCad silently drops a whole rules file on one unparseable construct, so
    the native DRC then judges netclass clearances only.  When a sidecar is
    present and the native report has findings attributed to ``netclass '...'``
    but none to a custom ``rule '...'``, the cross-gate did not apply kct's
    fab floors.  A clean report (no findings) proves nothing either way.
    """
    if not native_report.get("ran") or not options.pcb.with_suffix(".kicad_dru").is_file():
        return None
    raw = options.evidence_dir / "native-drc-raw.json"
    if not raw.is_file():
        return None
    from kicad_tools.drc import DRCReport
    from kicad_tools.drc.report import netclass_only_attribution

    try:
        netclass, rule = netclass_only_attribution(DRCReport.load(raw))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("could not inspect native DRC rule attribution: %s", exc)
        return None
    if netclass and not rule:
        detail = (
            f"{options.pcb.with_suffix('.kicad_dru').name} is present but all {netclass} "
            "attributed native DRC finding(s) cite netclass rules and none cite a "
            "custom rule; KiCad probably dropped the rules file."
        )
        return CheckOutcome(
            name="dru_loaded",
            status=FAILED,
            detail=detail,
            blockers=[
                f"{detail} Check it for ';' comments or '=~ /regex/' conditions (Issue #8039)."
            ],
        )
    return None


def _gate_lvs(check_report: dict) -> tuple[CheckOutcome, dict]:
    """Require *meaningful* LVS evidence, not merely a green sub-check.

    A vacuous comparison (#4006 — the schematic bound zero pins, so the
    comparator observed nothing) can never be clean; it is "not run".
    """
    meta = (
        check_report.get("meta_checks", {})
        if isinstance(check_report.get("meta_checks"), dict)
        else {}
    )
    lvs = meta.get("lvs") if isinstance(meta.get("lvs"), dict) else None
    if not lvs:
        return (
            CheckOutcome(
                name="lvs",
                status=NOT_RUN,
                detail="No LVS evidence in the kct check report.",
                blockers=["LVS evidence is missing; layout-vs-schematic was not verified."],
            ),
            {},
        )
    status = str(lvs.get("status", "NOT RUN"))
    bound = lvs.get("copper_bound_pad_count")
    vacuous = lvs.get("copper_vacuous") is True or bound == 0
    mismatches = len(lvs.get("mismatches") or []) + len(lvs.get("copper_mismatches") or [])
    metrics = {
        "lvs_clean": status == "PASSED" and not vacuous and mismatches == 0,
        "lvs_mismatches": mismatches,
    }
    if vacuous:
        return (
            CheckOutcome(
                name="lvs",
                status=NOT_RUN,
                detail="LVS comparison is vacuous (0 schematic pins bound); no evidence.",
                blockers=["LVS evidence is vacuous (0 bound pins); nothing was compared."],
            ),
            {"lvs_clean": False, "lvs_mismatches": mismatches},
        )
    if status != "PASSED" or mismatches:
        return (
            CheckOutcome(
                name="lvs",
                status=FAILED if status == "FAILED" or mismatches else NOT_RUN,
                detail=f"LVS {status} with {mismatches} mismatch(es).",
                blockers=[f"LVS reports {mismatches} mismatch(es) (status {status})."],
            ),
            metrics,
        )
    return (
        CheckOutcome(
            name="lvs",
            status=PASSED,
            detail=f"LVS PASSED over {bound if bound is not None else 'all'} bound pad(s).",
        ),
        metrics,
    )


def _baseline_pcb(spec: Path) -> Path | None:
    """Resolve ``--baseline`` (file, board dir or bundle) to a ``.kicad_pcb``."""
    if spec.is_file():
        return spec if spec.suffix == ".kicad_pcb" else None
    if not spec.is_dir():
        return None
    found = _find_pcb(spec)
    if found is not None:
        return found
    for pcb in sorted(spec.rglob("*.kicad_pcb")):
        if not pcb.name.endswith("-bak.kicad_pcb"):
            return pcb
    return None


def _baseline_candidates(options: ReadinessOptions) -> list[Path]:
    """Previous boards/bundles sitting beside the output directory (Issue #8664)."""
    parent = options.output_dir.parent
    found: list[Path] = []
    if not parent.is_dir():
        return found
    current = options.pcb.resolve()
    for entry in sorted(parent.iterdir()):
        is_board = entry.is_file() and entry.suffix == ".kicad_pcb" and entry.resolve() != current
        is_bundle = (
            entry.is_dir()
            and entry.name.startswith(options.output_dir.name)
            and entry.resolve() != options.output_dir.resolve()
            and _baseline_pcb(entry) is not None
        )
        if is_board or is_bundle:
            found.append(entry)
    return found


def _introduced_warning_counts(
    options: ReadinessOptions, engines: Engines, check_report: dict
) -> tuple[tuple[dict[str, int], dict[str, int]] | None, str | None]:
    """Per-rule warnings introduced since ``options.baseline``.

    Returns ``((introduced, baseline_counts), error)``; exactly one of the two
    is non-``None``. ``baseline_counts`` is the baseline's own per-rule warning
    count (Issue #8673), not back-computed from the introduced rows.
    """
    from kicad_tools.cli.check_diff import diff_reports

    assert options.baseline is not None
    pcb = _baseline_pcb(options.baseline)
    if pcb is None:
        return None, f"--baseline {options.baseline} contains no readable .kicad_pcb"
    report_path = options.evidence_dir / "kct-check-baseline.json"
    run = engines.kct_check(pcb, options.manufacturer, report_path, options.check_args)
    if not run.ok or not report_path.is_file():
        return None, f"baseline {pcb} could not be checked: {run.detail}"
    try:
        old = _read_json(report_path)
    except (OSError, ValueError) as exc:
        return None, f"baseline report unreadable: {exc}"
    result = diff_reports(old, check_report)
    counts: dict[str, int] = {}
    for row in result["introduced"]:
        if row.get("severity") == "warning":
            rule = str(row.get("rule_id") or "unknown")
            counts[rule] = counts.get(rule, 0) + 1
    return (dict(sorted(counts.items())), _warning_counts(old)), None


def _reviewed_spacing_rows(report: dict) -> list[tuple[str, str, float, float]]:
    """Return the identified, measured assembly gaps, preserving duplicate findings."""
    rows = []
    for item in report.get("violations", []):
        if not isinstance(item, dict) or item.get("rule_id") != "tht_smd_spacing":
            continue
        if item.get("severity") == "info":
            continue
        key, evidence = item.get("key"), item.get("evidence_hash")
        actual, required = item.get("actual_value"), item.get("required_value")
        if not isinstance(actual, (int, float)) or not isinstance(required, (int, float)):
            return []
        if (
            item.get("severity") != "warning"
            or item.get("status") != "warning"
            or item.get("waived") is not False
            or not isinstance(key, str)
            or not key
            or not isinstance(evidence, str)
            or not evidence
            or any(isinstance(v, bool) or not math.isfinite(v) for v in (actual, required))
        ):
            return []
        rows.append((key, evidence, actual, required))
    return sorted(rows)


#: The ``copper_weights`` key holding the DFM table *receipt*: how the resolved
#: entry's thresholds were serialized (table version, construction, scopes,
#: sources). Its shape follows the table schema, not the board (v4 before
#: Issue #10925, v5 after), so it is not part of the effective check profile;
#: the thresholds a spacing review depends on are bound into each measured
#: row's ``required_value`` (Issue #11373).
_DFM_TABLE_RECEIPT = "dfm_table"


def _check_profile(report: dict) -> dict:
    """What selects a check report's thresholds: manufacturer, layers, PCB and copper weights."""
    weights = report.get("copper_weights")
    if isinstance(weights, dict):
        weights = {k: v for k, v in weights.items() if k != _DFM_TABLE_RECEIPT}
    return {
        "manufacturer": report.get("manufacturer"),
        "layers": report.get("layers"),
        "copper_weights": weights,
        "pcb_sha256": report.get("pcb_sha256"),
    }


def _matches_packaged_spacing_review(options: ReadinessOptions, current: dict) -> bool:
    """Verify the prior assembly review against its receipt, manifest and measured gaps."""
    receipt = read_readiness(options.board_dir, layout=readiness_layout(options))
    if (
        receipt.get("status") != "ready"
        or receipt.get("mode") != "assembly"
        or receipt.get("manufacturer") != options.manufacturer
        or current.get("manufacturer") != options.manufacturer
        or not any(c["name"] == "warning_review" for c in receipt.get("checks", []))
    ):
        return False
    manifest_path = options.output_dir / "manifest.json"
    try:
        # read_readiness has checked the recorded input hashes, including the
        # fab-profile sidecars. Require the selected PCB and the actual manifest.
        validate_source_pcb(
            receipt,
            options.pcb.resolve(),
            _input_base(options).resolve(),
            _report_path(options).parent,
        )
        pcb_digest = receipt["inputs"][_rel(options, options.pcb)]
        if _rel(options, manifest_path) not in receipt["inputs"]:
            return False
        manifest = _read_json(manifest_path)
        acknowledged = manifest.get("acknowledged_warning_rules")
        if (
            manifest.get("mode") != "assembly"
            or manifest.get("manufacturer") != options.manufacturer
            or not isinstance(acknowledged, list)
            or "tht_smd_spacing" not in acknowledged
        ):
            return False
        record = manifest["files"]["kct-check.json"]
        raw = (options.output_dir / "kct-check.json").read_bytes()
        if record["size"] != len(raw) or record["sha256"] != hashlib.sha256(raw).hexdigest():
            return False
        saved = json.loads(raw)
        if (
            not isinstance(saved, dict)
            or type(saved.get("layers")) is not int
            or not isinstance(saved.get("copper_weights"), dict)
            or current.get("pcb_sha256") != pcb_digest
            or _check_profile(saved) != _check_profile(current)
        ):
            return False
        measured = _reviewed_spacing_rows(current)
        reviewed_count = manifest["warning_counts_by_rule"]["tht_smd_spacing"]
        return (
            bool(measured)
            and type(reviewed_count) is int
            and reviewed_count == len(measured)
            and measured == _reviewed_spacing_rows(saved)
        )
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def _gate_warning_review(
    options: ReadinessOptions, check_report: dict, engines: Engines | None = None
) -> tuple[CheckOutcome, dict[str, int]]:
    """Gate 4b — per-rule warning table + assembly-affecting acknowledgement."""
    counts = _warning_counts(check_report)
    # Issue #8884: derived from the advisory ``routing_quality`` object.
    off_axis_layers = off_axis_layer_warning_count(check_report.get("routing_quality"))
    if off_axis_layers:
        counts = dict(sorted({**counts, RULE_OFF_AXIS_LENGTH_WARNING: off_axis_layers}.items()))
    table = _format_warning_table(counts)
    introduced: dict[str, int] = {}
    if options.baseline is not None:
        found, error = _introduced_warning_counts(options, engines or Engines(), check_report)
        if found is None:
            return (
                CheckOutcome(
                    name="warning_review",
                    status=FAILED,
                    detail=f"Baseline comparison failed: {error}",
                    blockers=[f"Baseline comparison failed: {error}"],
                ),
                counts,
            )
        introduced, old_counts = found
        options.baseline_record = {
            "baseline": str(options.baseline),
            "introduced": introduced,
            "previous_counts": old_counts,
            "current_counts": counts,
        }
    else:
        candidates = _baseline_candidates(options)
        if candidates:
            names = ", ".join(c.name for c in candidates)
            print(
                f"NOTICE: previous revision found beside the output directory ({names}); "
                "warnings were not compared. Pass --baseline <path> to diff against it "
                "(Issue #8664).",
                file=sys.stderr,
            )
    intro_block = sorted(
        rule
        for rule, n in introduced.items()
        if n and rule in ASSEMBLY_AFFECTING_RULES and rule not in options.ack_warnings
    )
    if intro_block:
        named = ", ".join(
            f"{rule} +{introduced[rule]} (now {counts.get(rule, 0)})" for rule in intro_block
        )
        return (
            CheckOutcome(
                name="warning_review",
                status=FAILED,
                detail=(
                    f"Assembly-affecting warnings introduced since baseline: {named}. "
                    f"Table: {table}."
                ),
                blockers=[
                    "Assembly-affecting warnings introduced since baseline "
                    f"({named}); acknowledge with --ack-warnings or fix them."
                ],
            ),
            counts,
        )
    reused_spacing = (
        options.operation == "verify"
        and options.assembly
        and "tht_smd_spacing" in counts
        and "tht_smd_spacing" not in options.ack_warnings
        and _matches_packaged_spacing_review(options, check_report)
    )
    accepted = (
        options.ack_warnings | {"tht_smd_spacing"} if reused_spacing else options.ack_warnings
    )
    unacknowledged = sorted(
        rule
        for rule, count in counts.items()
        if count and rule in ASSEMBLY_AFFECTING_RULES and rule not in accepted
    )
    if unacknowledged:
        named = ", ".join(f"{rule}={counts[rule]}" for rule in unacknowledged)
        return (
            CheckOutcome(
                name="warning_review",
                status=FAILED,
                detail=f"Unacknowledged assembly-affecting warnings: {named}. Table: {table}.",
                blockers=[
                    "Unacknowledged assembly-affecting warnings "
                    f"({named}); acknowledge with --ack-warnings or fix them."
                ],
            ),
            counts,
        )
    trace_open = sorted(
        rule
        for rule, count in counts.items()
        if count and is_trace_quality_rule(rule) and not options.ack_trace_quality.get(rule)
    )
    if trace_open:
        named = ", ".join(f"{rule}={counts[rule]}" for rule in trace_open)
        return (
            CheckOutcome(
                name="warning_review",
                status=FAILED,
                detail=f"Trace-quality warnings remain after cleanup: {named}. Table: {table}.",
                blockers=[
                    f"Trace-quality warnings remain after cleanup ({named}); fix the copper "
                    "or acknowledge each rule with --ack-trace-quality RULE=REASON."
                ],
            ),
            counts,
        )
    acked = sorted(options.ack_warnings & set(counts))
    suffix = f" Acknowledged: {', '.join(acked)}." if acked else ""
    if reused_spacing:
        suffix += " The measured tht_smd_spacing findings match the reviewed manufacturing package."
    if introduced:
        suffix += (
            " Introduced since baseline (non-blocking): " + _format_warning_table(introduced) + "."
        )
    return (
        CheckOutcome(
            name="warning_review",
            status=PASSED,
            detail=f"Per-rule warning table reviewed: {table}.{suffix}",
        ),
        counts,
    )


def _gate_hv_isolation(options: ReadinessOptions) -> CheckOutcome | None:
    """Gate 4 (conditional) — refuse to sign off an un-evaluated HV path.

    Runs the SAME creepage/clearance audit ``kct audit --hv-standard`` uses
    (:func:`kicad_tools.audit.check_isolation`, extracted from
    ``ManufacturingAudit._check_isolation`` for exactly this reuse) against
    the checked PCB and net-class-map sidecar.  A free-text description of
    the requirement can no longer establish ``passed`` by itself (issue
    #5807) — only a measured, thresholded creepage/clearance census bound to
    *this* PCB and net-class-map can.  There is no stored/cached evidence
    file this gate trusts as input, so there is nothing that can go stale:
    every run recomputes the census from the current PCB and sidecar bytes.

    A project that declares ``[[readiness.hv_state]]`` installation states
    (Issue #10782) is audited once per state under its own voltage map
    (:func:`_gate_hv_states`); the single ``--voltage-map`` path keeps its
    one-audit evidence document unchanged.

    Boards with neither named states nor HV-class nets omit this check.
    Verification also checks for states removed since the generated receipt.
    """
    class_map = options.net_class_map
    classes = _read_json(class_map) if class_map is not None and class_map.is_file() else {}
    hv_nets = sorted(
        net
        for net, spec in classes.items()
        if isinstance(spec, dict)
        and str(spec.get("name", "")).strip().lower() == options.hv_net_class.strip().lower()
    )
    reference_error = None
    try:
        recorded = _recorded_hv_states(options)
    except ValueError as exc:
        recorded, reference_error = {}, str(exc)
    if not hv_nets and not options.hv_states and not recorded:
        return None

    from kicad_tools.audit import check_isolation
    from kicad_tools.schema.pcb import PCB

    options.evidence_dir.mkdir(parents=True, exist_ok=True)
    evidence_path = options.evidence_dir / "hv-isolation.json"
    evidence_rel = _rel(options, evidence_path)

    try:
        pcb = PCB.load(str(options.pcb))
    except Exception as exc:
        evidence = {
            "pcb_sha256": _sha256_file(options.pcb) if options.pcb.is_file() else None,
            "error": f"PCB could not be loaded for the isolation audit: {exc}",
        }
        evidence_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
        return CheckOutcome(
            name="hv_isolation",
            status=NOT_RUN,
            evidence=evidence_rel,
            detail=f"HV nets declared but the PCB could not be loaded for isolation audit: {exc}",
            blockers=[f"Isolation audit could not load the checked PCB: {exc}"],
        )

    def audit(voltage_map: Path | None) -> IsolationStatus:
        return check_isolation(
            pcb,
            options.pcb,
            hv_net_class=options.hv_net_class,
            net_class_map_path=options.net_class_map,
            hv_min_mm=options.hv_min,
            hv_standard=options.hv_standard,
            hv_working_voltage=options.hv_working_voltage,
            hv_pollution_degree=options.hv_pollution_degree,
            hv_material_group=options.hv_material_group,
            voltage_map_path=voltage_map,
            waive_same_footprint=options.hv_waive_same_footprint,
            waive_attach_zone=options.hv_waive_attach_zone,
        )

    class_map_hash = (
        _sha256_file(class_map) if class_map is not None and class_map.is_file() else None
    )
    if options.hv_states or recorded:
        return _gate_hv_states(
            options,
            audit,
            evidence_path,
            evidence_rel,
            net_class_map_sha256=class_map_hash,
            hv_net_count=len(hv_nets),
            recorded=recorded,
            reference_error=reference_error,
        )

    status = audit(options.hv_voltage_map)
    evidence_path.write_text(
        json.dumps(
            {
                "pcb_sha256": _sha256_file(options.pcb),
                "net_class_map_sha256": class_map_hash,
                "hv_net_class": options.hv_net_class,
                "hv_min_mm": options.hv_min,
                "hv_standard": options.hv_standard,
                "hv_working_voltage": options.hv_working_voltage,
                "hv_pollution_degree": options.hv_pollution_degree,
                "hv_material_group": options.hv_material_group,
                "voltage_map": (
                    _rel(options, options.hv_voltage_map) if options.hv_voltage_map else None
                ),
                "voltage_map_sha256": (
                    _sha256_file(options.hv_voltage_map) if options.hv_voltage_map else None
                ),
                "waive_same_footprint": options.hv_waive_same_footprint,
                "waive_attach_zone": options.hv_waive_attach_zone,
                "waived_count": status.waived_count,
                "gate_passed": status.passed if status.threshold_supplied else None,
                "isolation": status.to_dict(),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    verdict, detail, blockers = _isolation_verdict(status, len(hv_nets))
    return CheckOutcome(
        name="hv_isolation",
        status=verdict,
        evidence=evidence_rel,
        detail=detail,
        blockers=blockers,
    )


def _isolation_verdict(status: IsolationStatus, hv_net_count: int) -> tuple[str, str, list[str]]:
    """``(check status, detail, blockers)`` for one isolation audit.

    The one rule ladder every audit this gate runs goes through -- a single-map
    receipt applies it to its one audit, a declared-states receipt to each
    state (Issue #10782) -- so no state is judged by a laxer rule than the map
    it replaces.
    """
    if status.mains_suspected_unclassified:
        return FAILED, status.details, [status.details]
    if not status.hv_present:
        if not hv_net_count:
            detail = "The state's voltage map resolved no HV nets on the checked PCB."
            return NOT_RUN, detail, [detail]
        # The sidecar declares an HV class but the audited PCB resolved none —
        # a net-class-map/PCB mismatch (e.g. a sidecar left over from a
        # different board revision).  Never a silent skip once we got this far.
        return (
            NOT_RUN,
            f"net-class-map declares {hv_net_count} HV net(s) but the audited "
            "PCB resolved none; the sidecar may not match this board.",
            [
                "HV net-class-map/PCB mismatch: the checked PCB resolves no HV "
                "nets under the declared sidecar."
            ],
        )
    if status.could_not_verify:
        return NOT_RUN, status.details, [f"Isolation audit could not verify: {status.details}"]
    if not status.threshold_supplied:
        return (
            NOT_RUN,
            f"{len(status.hv_nets)} HV net(s) present with no isolation "
            "requirement specified (--hv-min / --hv-standard).",
            [
                f"HV nets present ({', '.join(status.hv_nets[:5])}) but no isolation "
                "requirement was supplied; pass --hv-standard (with "
                "--hv-working-voltage/--hv-pollution-degree) or --hv-min, "
                "the same inputs `kct audit --hv-standard ...` requires."
            ],
        )
    if not status.passed:
        return FAILED, status.details, [f"HV isolation audit failed: {status.details}"]
    return PASSED, status.details, []


def _recorded_hv_states(options: ReadinessOptions) -> dict[str, tuple[str, str]] | None:
    """Read state names, map paths and digests from receipt-bound evidence.

    None means there is no generated receipt to compare. An existing receipt
    without named states supplies an empty reference. Unreadable receipts and
    unbound evidence cannot establish a reference for verification.
    """
    if options.operation != "verify":
        return None
    try:
        receipt = json.loads(_report_path(options).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError("generated readiness receipt is unreadable or malformed") from exc
    if not isinstance(receipt, dict) or not receipt:
        raise ValueError("generated readiness receipt is malformed")
    evidence = receipt.get("evidence")
    rel = evidence.get("hv_isolation") if isinstance(evidence, dict) else None
    if rel is None:
        return {}
    base = _input_base(options).resolve()
    if (
        not isinstance(rel, str)
        or Path(rel).is_absolute()
        or ".." in Path(rel).parts
        or "\\" in rel
    ):
        raise ValueError("generated receipt has an invalid HV evidence path")
    path = (base / rel).resolve()
    if not path.is_relative_to(base):
        raise ValueError("generated receipt HV evidence path leaves the package")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError("generated receipt HV evidence is unreadable") from exc
    inputs = receipt.get("inputs")
    if not isinstance(inputs, dict) or not readiness_input_hash_matches(rel, raw, inputs.get(rel)):
        raise ValueError("HV evidence does not match the generated receipt's input hash")
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise ValueError("generated receipt HV evidence is malformed") from exc
    states = document.get("states", []) if isinstance(document, dict) else None
    if not isinstance(states, list):
        raise ValueError("generated receipt HV state evidence is malformed")
    external = receipt.get("external_inputs", {})
    if not isinstance(external, dict):
        raise ValueError("generated receipt external input hashes are malformed")
    recorded: dict[str, tuple[str, str]] = {}
    for entry in states:
        if not isinstance(entry, dict):
            raise ValueError("generated receipt HV state is malformed")
        name = entry.get("name")
        voltage_map = entry.get("voltage_map")
        digest = entry.get("voltage_map_sha256")
        if (
            not isinstance(name, str)
            or not isinstance(voltage_map, str)
            or not isinstance(digest, str)
            or name in recorded
        ):
            raise ValueError("generated receipt HV state names or map bindings are invalid")
        if digest not in (inputs.get(voltage_map), external.get(voltage_map)):
            raise ValueError(f"generated receipt has no matching input hash for HV state '{name}'")
        recorded[name] = (voltage_map, digest)
    return recorded


def _gate_hv_states(
    options: ReadinessOptions,
    audit: Callable[[Path | None], IsolationStatus],
    evidence_path: Path,
    evidence_rel: str,
    *,
    net_class_map_sha256: str | None,
    hv_net_count: int,
    recorded: dict[str, tuple[str, str]] | None,
    reference_error: str | None,
) -> CheckOutcome:
    """Gate 4 for declared installation states (Issue #10782).

    One audit per ``[[readiness.hv_state]]`` entry against the same checked
    PCB and settings, one evidence document with one entry per state, one
    verdict: every state must pass.  ``--verify`` additionally compares each
    state's map hash with the generated receipt, so a map -- or a declaration
    -- that changed since sign-off fails even when the drifted map would have
    passed on its own.
    """
    binding = {
        "pcb_sha256": _sha256_file(options.pcb),
        "net_class_map_sha256": net_class_map_sha256,
        "hv_net_class": options.hv_net_class,
        "hv_min_mm": options.hv_min,
        "hv_standard": options.hv_standard,
        "hv_working_voltage": options.hv_working_voltage,
        "hv_pollution_degree": options.hv_pollution_degree,
        "hv_material_group": options.hv_material_group,
        "waive_same_footprint": options.hv_waive_same_footprint,
        "waive_attach_zone": options.hv_waive_attach_zone,
    }
    regenerate = "regenerate the package with --generate"
    entries: list[dict[str, Any]] = []
    detail_parts: list[str] = []
    blockers: list[str] = []
    for state in options.hv_states:
        status = audit(state.voltage_map)
        verdict, detail, reasons = _isolation_verdict(status, hv_net_count)
        # Receipt inputs are board-local, or project-relative in a declared
        # output layout. A sibling uses the project-relative external_inputs key.
        base = _input_base(options)
        if not state.voltage_map.is_relative_to(base):
            base = options.root
        map_rel = state.voltage_map.relative_to(base).as_posix()
        map_sha = _sha256_file(state.voltage_map)
        drift = None
        if recorded is not None:
            expected = recorded.get(state.name)
            if reference_error:
                drift = reference_error
            elif expected is None:
                drift = "not recorded in the generated receipt"
            elif expected[0] != map_rel:
                drift = f"voltage map path changed since the generated receipt ({expected[0]} -> {map_rel})"
            elif expected[1] != map_sha:
                drift = f"voltage map changed since the generated receipt (sha256 {expected[1]} -> {map_sha})"
            if drift is not None:
                # Drift is a definite failure, whatever the drifted map's own audit said.
                verdict = FAILED
                detail = f"{detail.rstrip('.')}; {drift}"
                blockers.append(f"HV state '{state.name}': {drift}; {regenerate}.")
        entry: dict[str, Any] = {
            "name": state.name,
            "status": verdict,
            "voltage_map": map_rel,
            "voltage_map_sha256": map_sha,
            **binding,
            "waived_count": status.waived_count,
            "gate_passed": status.passed if status.threshold_supplied else None,
            "isolation": status.to_dict(),
        }
        if recorded is not None:
            entry["drift"] = drift
        entries.append(entry)
        detail_parts.append(f"{state.name}: {verdict} - {detail}")
        blockers.extend(f"HV state '{state.name}': {reason}" for reason in reasons)

    declaration_drift: list[str] = []
    if recorded is not None:
        if reference_error:
            declaration_drift.append(reference_error)
        elif not recorded:
            declaration_drift.append("generated receipt recorded no HV state evidence")
        declaration_drift.extend(
            f"generated receipt covered HV state '{name}' that the project no longer declares"
            for name in sorted(set(recorded) - {state.name for state in options.hv_states})
        )
    blockers.extend(f"{finding}; {regenerate}." for finding in declaration_drift)

    verdicts = [entry["status"] for entry in entries]
    if FAILED in verdicts or declaration_drift:
        overall = FAILED
    elif NOT_RUN in verdicts:
        overall = NOT_RUN
    else:
        overall = PASSED
    detail_text = f"{len(entries)} HV state(s): " + "; ".join(detail_parts)
    if declaration_drift:
        detail_text += " " + "; ".join(declaration_drift) + "."
    evidence: dict[str, Any] = {
        **binding,
        "gate_passed": overall == PASSED,
        "waived_count": sum(entry["waived_count"] for entry in entries),
        "states": entries,
    }
    if recorded is not None:
        evidence["declaration_drift"] = declaration_drift
    evidence_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    return CheckOutcome(
        name="hv_isolation",
        status=overall,
        evidence=evidence_rel,
        detail=detail_text,
        blockers=blockers,
    )


# ---------------------------------------------------------------------------
# Packaging gates
# ---------------------------------------------------------------------------


#: KiCad per-user / transient files (Issue #6076).  kicad-cli writes them as a
#: side effect (a ``.kicad_prl`` beside every board it saves), and VCS ignores
#: them, so they can never be hash-bound evidence or shipped package content:
#: a fresh clone would read every report pinning one as "checked files are
#: missing".
_TRANSIENT_SUFFIXES = frozenset({".kicad_prl", ".lck"})
_TRANSIENT_NAMES = frozenset({"fp-info-cache", ".DS_Store"})


def _is_transient_local(path: Path) -> bool:
    """True for KiCad/OS per-user or transient files that must not be evidence."""
    if path.suffix in _TRANSIENT_SUFFIXES or path.name in _TRANSIENT_NAMES:
        return True
    return any(part == "__pycache__" or part.endswith("-backups") for part in path.parts)


def _bundle_files(output_dir: Path, exclude: Sequence[str] = ()) -> list[Path]:
    excluded = set(exclude)
    return sorted(
        p
        for p in output_dir.rglob("*")
        if p.is_file()
        and p.relative_to(output_dir).as_posix() not in excluded
        and not _is_private_hold(p.relative_to(output_dir))
        and not _is_transient_local(p.relative_to(output_dir))
    )


def _write_full_manifest(options: ReadinessOptions, warning_counts: dict[str, int]) -> Path:
    """Regenerate ``manifest.json`` so it checksums the ENTIRE bundle.

    ``kct export``'s manifest only covers what export itself produced; the
    drawings and README added afterwards would otherwise ride along
    unchecksummed, breaking the "upload as-is" contract (tapeout Gate 8).
    """
    manifest_path = options.output_dir / "manifest.json"
    manifest = _read_json(manifest_path)
    files = {
        path.relative_to(options.output_dir).as_posix(): {
            "sha256": _sha256_file(path),
            "size": path.stat().st_size,
        }
        for path in _bundle_files(options.output_dir, exclude=("manifest.json",))
    }
    manifest.update(
        {
            "version": manifest.get("version", "1.0"),
            "producer": "kct readiness",
            "generated_at": options.checked_at or _iso_now(),
            "manufacturer": options.manufacturer,
            "mode": options.mode,
            "files": files,
            "board": {"name": options.pcb.stem, "pcb_file": options.pcb.name},
            "warning_counts_by_rule": dict(sorted(warning_counts.items())),
            "acknowledged_warning_rules": sorted(options.ack_warnings),
            "acknowledged_trace_quality": dict(sorted(options.ack_trace_quality.items())),
            "copper_cleanup": options.cleanup_record,
            "assembly_prep": options.assembly_prep_record,
            "copper_weights": _declared_copper_weights(options.pcb),
        }
    )
    deviation = _declared_reference_height_deviation(options)
    if deviation is not None:
        manifest["declared_deviations"] = [deviation]
    else:
        manifest.pop("declared_deviations", None)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest_path


_SUPPORTED_LAYOUT = (
    "Supported layout: keep every dependency inside one project root and pass it "
    "explicitly with --project-root, e.g. project/{schematics,symbols,pcb}/ run as "
    "`kct readiness project/pcb/board.kicad_pcb --sch project/schematics/board.kicad_sch "
    "--project-root project`. Only files the project references are collected; "
    "ancestor directories are never copied."
)


def _outside_root_message(what: str, kind: str, root_given: bool) -> str:
    where = "the --project-root" if root_given else "the package root"
    return f"Project {kind} is outside {where}: {what}. {_SUPPORTED_LAYOUT}"


def _schematic_hierarchy(schematic: Path, limit: Path, root_given: bool = True) -> list[Path]:
    """The schematic plus every sub-sheet it references, contained within *limit*."""
    from kicad_tools.report.utils import walk_schematic_hierarchy

    walked = walk_schematic_hierarchy(schematic, lambda sheet: sheet.is_relative_to(limit))
    if walked.outside:
        raise ValueError(_outside_root_message(str(walked.outside[0]), "sheet", root_given))
    if walked.missing:
        raise ValueError(f"Project dependency is missing: {walked.missing[0]}")
    return walked.sheets


def _project_dependencies(
    pcb: Path, limit: Path | None = None, explicit_root: bool = False
) -> list[Path]:
    """Inventory native project dependencies independently of the package manifest.

    *limit* is the containment boundary (default: the PCB's own directory).  A
    ``${KIPRJMOD}/../...`` library reference may resolve outside the PCB
    directory only when it stays inside *limit* (Issue #5813).
    """
    from kicad_tools.export.project_models import drop_excluded_bodies

    root = pcb.parent
    boundary = (limit or root).resolve()
    real_root = root.resolve()
    # Only this board's own project files (stem of the PCB); sibling revisions
    # and KiCad ``*_backup_*`` schematics are not its dependencies (#8727).
    # Schematics arrive through ``_schematic_hierarchy``.
    files = _project_libraries(real_root, boundary, explicit_root)
    for suffix in (".kicad_pro", ".kicad_dru"):
        sidecar = pcb.with_suffix(suffix)
        if sidecar.is_file():
            files.add(sidecar)
    files.update(_kiprjmod_model_bodies(pcb, real_root, boundary, explicit_root))
    # An EasyEDA/LCSC body is never part of the project package (#7686), however
    # a library folder or a ``${KIPRJMOD}`` model ref reached it.
    return drop_excluded_bodies(sorted(files))


def _project_libraries(real_root: Path, boundary: Path, explicit_root: bool) -> set[Path]:
    """Project-local library tables and their members, shared by snapshots and packaging."""
    from kicad_tools.export.manufacturing import (
        is_project_library_directory,
        project_library_members,
    )

    files: set[Path] = set()
    for directory in real_root.iterdir():
        if directory.is_dir() and is_project_library_directory(directory.name):
            files.update(project_library_members(directory, real_root))
    for table in (real_root / "fp-lib-table", real_root / "sym-lib-table"):
        if not table.is_file():
            continue
        files.add(table)
        for lib in parse_file(table).find_children("lib"):
            uri_node = lib.find("uri")
            uri = uri_node.get_string(0) if uri_node is not None else None
            if not uri:
                continue
            if "${KIPRJMOD}" in uri:
                dependency = Path(uri.replace("${KIPRJMOD}", str(real_root)))
            elif not Path(uri).is_absolute() and "$" not in uri:
                dependency = real_root / uri
            else:
                continue  # Installed KiCad libraries are identified by the native engine.
            # Lexically normalised from the *resolved* PCB directory, so any
            # remaining difference from ``resolve()`` is a symlink on the path.
            dependency = Path(os.path.normpath(dependency))
            resolved = dependency.resolve()
            if not resolved.is_relative_to(boundary):
                raise ValueError(_outside_root_message(uri, "dependency", explicit_root))
            if not dependency.exists():
                raise ValueError(f"Project dependency is missing: {uri}")
            if dependency.is_dir():
                if resolved != real_root and real_root.is_relative_to(resolved):
                    raise ValueError(
                        f"Project dependency {uri} contains the PCB directory; "
                        "reference a specific library instead. " + _SUPPORTED_LAYOUT
                    )
                if resolved == real_root and table.name == "fp-lib-table":
                    # A footprint library at the project root uses its top-level modules.
                    members = [p for p in dependency.glob("*.kicad_mod") if p.is_file()]
                else:
                    members = [p for p in dependency.rglob("*") if p.is_file()]
            else:
                members = [dependency]
            for member in members:
                if not member.resolve().is_relative_to(boundary):
                    raise ValueError(
                        _outside_root_message(str(member), "dependency", explicit_root)
                    )
                if member.resolve() != member:
                    # The archive and the candidate are laid out by real location,
                    # so an alias would leave the referenced path dangling (#5813).
                    raise ValueError(
                        f"Ambiguous project dependency path: {uri} reaches {member} through "
                        f"a symlink to {member.resolve()}; reference the real file "
                        "location in the library table instead."
                    )
            files.update(members)
    return files


def _kiprjmod_model_bodies(
    pcb: Path, real_root: Path, boundary: Path, explicit_root: bool
) -> set[Path]:
    """Existing ``${KIPRJMOD}``-relative 3D bodies the PCB's ``(model ...)`` nodes reference.

    They travel in ``kicad_project.zip`` like the local footprint library, so a
    bundled board opens with its bodies (Issue #7685).  A target that is absent
    is not an inventory error: ``model_coverage`` already reports it.
    """
    from kicad_tools.pcb.lcsc_guard import MODEL_SUFFIXES

    bodies: set[Path] = set()
    for uri in re.findall(r'\(model\s+"(\$\{KIPRJMOD\}[^"\n]*)"', pcb.read_text(errors="replace")):
        body = Path(os.path.normpath(uri.replace("${KIPRJMOD}", str(real_root))))
        if not body.is_file():
            continue
        if body.suffix.lower() not in MODEL_SUFFIXES:
            # Not a supported 3D body: the exporter leaves it out of the
            # package and records it as excluded, so the inventory must too.
            continue
        if not body.resolve().is_relative_to(boundary):
            raise ValueError(_outside_root_message(uri, "dependency", explicit_root))
        if body.resolve() != body:
            raise ValueError(
                f"Ambiguous project dependency path: {uri} reaches {body} through "
                f"a symlink to {body.resolve()}; reference the real file location instead."
            )
        bodies.add(body)
    return bodies


def _library_aliases(options: ReadinessOptions) -> list[Path]:
    """In-project symlinked library members, by the library path they are found under.

    Their archive name is that path, not their target's, so two notices sharing
    one target are each delivered (and verified) at their own library path.
    """
    from kicad_tools.export.project_models import drop_excluded_bodies

    if not options.pcb.is_file():
        return []
    real_root = options.pcb.parent.resolve()
    boundary = options.root.resolve()
    libraries = _project_libraries(real_root, boundary, options.project_root is not None)
    return drop_excluded_bodies(sorted(m for m in libraries if m != m.resolve()))


def _required_sources(options: ReadinessOptions) -> list[Path]:
    """Every (resolved) file the archived project must contain to be the checked design.

    This is the single inventory shared by archive collection and provenance, so
    nothing provenance requires can be missing from ``kicad_project.zip``. The
    ``VERSION.md`` kept beside the board is part of it, so the revision record
    travels with the editable project (Issue #10108).
    """
    from kicad_tools.export.project_identity import VERSION_FILE

    explicit = options.project_root is not None
    sources: set[Path] = set()
    if options.pcb.is_file():
        sources.add(options.pcb.resolve())
        aliases = set(_library_aliases(options))
        sources.update(
            p.resolve()
            for p in _project_dependencies(options.pcb, options.root, explicit)
            if p not in aliases
        )
        version = options.pcb.parent / VERSION_FILE
        if version.is_file():
            sources.add(version.resolve())
    if options.schematic is not None and options.schematic.is_file():
        sources.update(_schematic_hierarchy(options.schematic, options.root, explicit))
    if options.project is not None:
        sources.add(options.project.resolve())
    return sorted(sources)


def _external_dependencies(options: ReadinessOptions) -> list[Path]:
    """Collected files that live outside ``board_dir`` but inside the project root."""
    board = options.board_dir.resolve()
    sources = set(_required_sources(options))
    if options.net_class_map is not None:
        sources.add(options.net_class_map.resolve())
    for path in (_archive_current_paths_source(options), _archive_reinforcement_source(options)):
        if path is not None:
            sources.add(path.resolve())
    if options.schematic_spec is not None:
        sources.add(options.schematic_spec)
    # Declared-state voltage maps (Issue #10782) are staged like the sidecar so
    # the candidate audits the same bytes the release binds.
    sources.update(state.voltage_map for state in options.hv_states)
    return sorted(p for p in sources if not p.is_relative_to(board))


def _archive_layout(options: ReadinessOptions, sources: Sequence[Path]) -> ArchiveLayout:
    """Member names of the ``kicad_project.zip`` these inputs must deliver.

    Names are PCB-directory relative, or project-root relative once any required
    file lies outside the PCB directory (Issue #5813), so ``${KIPRJMOD}/../``
    references keep working inside the archive. The board, its rules, the
    project file and the root sheet are delivered under the project identity's
    basename (Issue #10108).
    """
    from kicad_tools.export.project_identity import archive_layout, project_identity

    identity = project_identity(options.pcb, options.project, options.schematic)
    base = options.pcb.parent.resolve()

    def in_board_directory(real: Path) -> str:
        return real.parent.relative_to(base).as_posix()

    def in_project_root(real: Path) -> str:
        return real.parent.relative_to(options.project_base).as_posix()

    directory_of = (
        in_board_directory
        if all(source.resolve().is_relative_to(base) for source in sources)
        else in_project_root
    )
    return archive_layout(identity, sources, directory_of, _library_aliases(options))


def _normalize_project_archive(options: ReadinessOptions) -> dict[str, Any] | None:
    """Make kicad_project.zip the editable project provenance requires (#5813, #10108).

    The exporter only archives the PCB directory's top level and its library
    folders.  Sub-sheets in a subdirectory, ``${KIPRJMOD}/../`` libraries and
    out-of-directory schematics are added here.  When any required file lies
    outside the PCB directory, members are re-rooted relative to the project
    root so that ``${KIPRJMOD}/../x`` references keep working inside the archive.

    The board, its rules, the project file and the root sheet then take the
    project identity's basename so KiCad opens them as one project.  A member
    the exporter already wrote is moved, never re-read, and a ``VERSION.md``
    member records the renaming: provenance must still see (and reject) an
    export that archived the wrong bytes.  When another file already occupies
    the delivered name, nothing is renamed and :class:`ProjectIdentityError`
    names both files.

    The board's 3D bodies are then carried under ``3dmodels/`` beside the
    delivered board (Issue #7688).  Returns the manifest's ``models`` section
    for that bundle, or ``None`` when the archive holds no board.
    """
    from kicad_tools.export.project_identity import ProjectIdentityError
    from kicad_tools.export.project_models import excluded_archive_members, packed_model_bytes
    from kicad_tools.pcb.reinforcement_sidecar import SIDECAR_SUFFIX

    archive = options.output_dir / "kicad_project.zip"
    if not archive.is_file():
        return None
    layout = _archive_layout(options, _required_sources(options))
    base = options.pcb.parent.resolve()
    rerooted = not all(source.is_relative_to(base) for source in layout.names)
    members = {}
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if info.filename in members:
                raise ProjectIdentityError(
                    f"duplicate file identities in kicad_project.zip: {info.filename}"
                )
            members[info.filename] = zf.read(info)
    prefix = base.relative_to(options.project_base).as_posix() if rerooted else "."
    board = options.pcb.resolve()
    board_names = {layout.checked(board), layout.names[board]}
    if prefix != "." and board_names.isdisjoint(members):
        # The generic ZIP may already be rooted at a narrower --project-root.
        # Prefix only the part between that boundary and the declaring project.
        local_board_dir = base.relative_to(options.root)
        local_names = {(local_board_dir / Path(name).name).as_posix() for name in board_names}
        if local_board_dir != Path(".") and not local_names.isdisjoint(members):
            prefix = options.root.relative_to(options.project_base).as_posix()
        rebuilt = {(Path(prefix) / name).as_posix(): data for name, data in members.items()}
    else:
        if prefix != "." and any(Path(name).name in members for name in board_names):
            raise ProjectIdentityError(
                "kicad_project.zip contains the selected board under both PCB-relative and "
                "project-root paths; keep only one editable project"
            )
        rebuilt = members.copy()
    version = layout.identity.version_source
    if version is not None and layout.record_name in rebuilt:
        if rebuilt[layout.record_name] not in (version.read_bytes(), layout.record):
            raise ProjectIdentityError(
                f"{layout.record_name} inside kicad_project.zip differs from the checked "
                "revision record; regenerate the export with the current VERSION.md"
            )
    for source, delivered in layout.names.items():
        checked = layout.checked(source)
        if delivered == checked:
            continue
        if delivered in rebuilt:
            if checked in rebuilt:
                raise ProjectIdentityError(
                    f"kicad_project.zip cannot deliver {checked} as {delivered}: another file "
                    "is already archived under that name. Keep only the selected board's "
                    "project beside it, or rename one of the two files"
                )
            continue
        if checked in rebuilt:
            rebuilt[delivered] = rebuilt.pop(checked)
    for source, delivered in layout.names.items():
        if delivered not in rebuilt:
            rebuilt[delivered] = source.read_bytes()
        rebuilt[delivered] = layout.member_bytes(source, rebuilt[delivered])
    # Engines may supply just the KiCad files. Carry the selected rule input
    # beside the delivered board without changing the root of the project ZIP.
    if options.net_class_map is not None and layout.net_class_map_member not in rebuilt:
        rebuilt[layout.net_class_map_member] = options.net_class_map.read_bytes()
    from kicad_tools.router.current_paths import current_paths_sidecar_candidates

    current_paths = _archive_current_paths_source(options)
    path_members = [
        path.as_posix()
        for board_name in (layout.names[board], layout.checked(board))
        for path in current_paths_sidecar_candidates(board_name)
        if path.as_posix() in rebuilt
    ]
    if path_members:
        # Move the effective archived bytes. Verification must still detect
        # stale declarations instead of silently replacing them from disk.
        data = rebuilt[path_members[0]]
        for member in set(path_members):
            del rebuilt[member]
        rebuilt[layout.current_paths_member] = data
    elif current_paths is not None:
        rebuilt[layout.current_paths_member] = current_paths.read_bytes()
    wire_source = _archive_reinforcement_source(options)
    checked_wire = layout.checked(board) + SIDECAR_SUFFIX
    delivered_wire = layout.names[board] + SIDECAR_SUFFIX
    if checked_wire != delivered_wire and checked_wire in rebuilt:
        if delivered_wire in rebuilt:
            raise ProjectIdentityError(
                f"kicad_project.zip contains both reinforcement records {checked_wire} "
                f"and {delivered_wire}"
            )
        rebuilt[delivered_wire] = rebuilt.pop(checked_wire)
    if wire_source is not None and delivered_wire not in rebuilt:
        rebuilt[delivered_wire] = wire_source.read_bytes()
    if layout.record is not None:
        rebuilt[layout.record_name] = layout.record
    else:
        rebuilt.pop(layout.record_name, None)
    delivered_names = set(layout.names.values())
    for name in [
        name
        for name in rebuilt
        if name.endswith((".kicad_pcb", ".kicad_pro", ".kicad_dru")) and name not in delivered_names
    ]:
        del rebuilt[name]
    models = _bundle_archive_models(options, layout.names[board], rebuilt)
    # The final member set, whichever step added a member: no EasyEDA/LCSC body.
    for name in excluded_archive_members(rebuilt):
        del rebuilt[name]
    if rebuilt != members:
        tmp = archive.with_suffix(".zip.tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in sorted(rebuilt):
                zf.writestr(name, rebuilt[name])
        os.replace(tmp, archive)
    if models is not None:
        models["growth_bytes"] = packed_model_bytes(archive, layout.names[board])
    return models


def _bundle_archive_models(
    options: ReadinessOptions, board_member: str, rebuilt: dict[str, bytes]
) -> dict[str, Any] | None:
    """Carry the board's 3D bodies under ``3dmodels/`` beside the delivered board (#7688).

    The plan is derived from the checked board and then applied to the
    archived one: a ref the exporter already bundled is left as it is, and
    every body that resolves on this host is added, so ``kct export`` and
    ``kct readiness`` deliver the same layout whichever engine ran the export.
    The archived board's other bytes are never re-read from disk here.
    """
    from kicad_tools.export.project_models import MODELS_DIR, bundle_project_models, place_models

    if board_member not in rebuilt or not options.pcb.is_file():
        return None
    try:
        bundle = bundle_project_models(
            options.pcb.read_bytes(), pcb_path=options.pcb, boundary=options.root
        )
        rebuilt[board_member] = bundle.rewrite(rebuilt[board_member])
    except Exception as exc:
        logger.warning("3D models were not bundled into kicad_project.zip: %s", exc)
        return None
    prefix = (PurePosixPath(board_member).parent / MODELS_DIR).as_posix() + "/"
    for name in [name for name in rebuilt if name.startswith(prefix)]:
        del rebuilt[name]
    rebuilt.update(place_models(bundle.members, board_member))
    return bundle.to_dict()


def _record_model_bundle(options: ReadinessOptions, models: dict[str, Any] | None) -> None:
    """Describe the archive's ``3dmodels/`` members in the manifest that will checksum them."""
    if models is None:
        return
    path = options.output_dir / "manifest.json"
    manifest = _read_json(path)
    manifest["models"] = models
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


_PROJECT_LIB_REEXPORT_HINT = (
    "bundle predates the exporter writing project-local libraries; "
    "re-run kct export (or kct readiness --generate)"
)


def _is_project_local_library_member(relative: str) -> bool:
    """Whether the archive member belongs to a project-local KiCad library."""
    from kicad_tools.export.manufacturing import is_project_library_directory

    parts = relative.split("/")
    if parts[-1] in ("fp-lib-table", "sym-lib-table"):
        return True
    return any(is_project_library_directory(part) for part in parts[:-1])


def _verify_project_provenance(options: ReadinessOptions) -> list[str]:
    """Match PCB and native dependencies by relative path, not basename.

    The board, its rules, the project file and the root sheet must appear under
    the delivered project's basename (Issue #10108), byte-equal to the checked
    sources once the declared packaging transforms are applied. A bundle
    written before that rule is accepted while it keeps every renamed file
    under its checked name, even when another archived file already holds the
    delivered name; mixing the two is not. When every problem is a
    project-local library member missing from the zip, one extra line says the
    bundle predates the exporter writing them (#8749). Pass/fail is unchanged.
    """
    from kicad_tools.export.project_models import (
        excluded_archive_members,
        packaged_board_matches,
    )
    from kicad_tools.pcb.lcsc_guard import MODEL_SUFFIXES
    from kicad_tools.pcb.reinforcement_sidecar import SIDECAR_SUFFIX
    from kicad_tools.router.current_paths import (
        CURRENT_PATHS_SIDECAR_BASENAME,
        current_paths_sidecar_candidates,
    )
    from kicad_tools.sidecars import net_class_map_sidecar_candidates

    archive = options.output_dir / "kicad_project.zip"
    problems: list[str] = []
    missing_members: list[str] = []
    try:
        sources = set(_required_sources(options)) | {options.pcb.resolve()}
        if options.schematic is not None:
            sources.add(options.schematic.resolve())
        sources.update(_library_aliases(options))
        layout = _archive_layout(options, sorted(sources))
        with zipfile.ZipFile(archive) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            if len(names) != len(set(names)):
                problems.append("duplicate file identities in kicad_project.zip")
            # Check the file an extracted board actually loads, including in
            # a legacy archive that retains the checked PCB basename.
            pcb = options.pcb.resolve()
            board_member = layout.names[pcb] if layout.names[pcb] in names else layout.checked(pcb)
            wire_member = board_member + SIDECAR_SUFFIX
            selected: dict[str, str | None] = {}
            for label, candidates, source in (
                (
                    "net-class map",
                    net_class_map_sidecar_candidates(board_member),
                    options.net_class_map,
                ),
                (
                    "current-path declarations",
                    current_paths_sidecar_candidates(board_member),
                    _archive_current_paths_source(options),
                ),
                (
                    "reinforcement record",
                    [Path(wire_member)],
                    _archive_reinforcement_source(options),
                ),
            ):
                member = next(
                    (p.as_posix() for p in candidates if p.as_posix() in names),
                    None,
                )
                selected[label] = member
                if source is None:
                    if member is not None:
                        problems.append(f"{member} inside kicad_project.zip has no checked source")
                elif member is None:
                    problems.append(f"No {label} for {board_member} in kicad_project.zip")
                elif zf.read(member) != source.read_bytes():
                    problems.append(
                        f"{member} inside kicad_project.zip differs from the checked source"
                    )
            for name in names:
                if name.endswith(".kicad_pcb" + SIDECAR_SUFFIX) and name != wire_member:
                    problems.append(f"{name} inside kicad_project.zip has no checked source")
            declared = selected["current-path declarations"]
            for name in names:
                basename = name.rsplit("/", 1)[-1]
                if name != declared and (
                    basename == CURRENT_PATHS_SIDECAR_BASENAME
                    or basename.endswith("." + CURRENT_PATHS_SIDECAR_BASENAME)
                ):
                    problems.append(f"{name} inside kicad_project.zip has no checked source")
            delivered_layout = False
            checked_layout: list[str] = []

            # The export's own record of the refs it rewrote: the checked board
            # is only compared against, never trusted to say what they were.
            recorded_models = _read_json(options.output_dir / "manifest.json").get("models") or {}
            bindings = recorded_models.get("bindings")
            left_as_written = frozenset(
                str(entry.get("path"))
                for kind in ("dangling", "excluded")
                for entry in recorded_models.get(kind) or ()
                if isinstance(entry, dict)
            )

            def matches(source: Path, archived: bytes, expected: bytes) -> bool:
                """The member is the checked source, its model refs bundled or not (#7688)."""
                return archived == expected or (
                    source == pcb and packaged_board_matches(archived, expected, bindings)
                )

            for source in sorted(sources):
                delivered, checked = layout.names[source], layout.checked(source)
                raw = source.read_bytes()
                if delivered in names and matches(
                    source, zf.read(delivered), layout.member_bytes(source, raw)
                ):
                    delivered_layout = delivered_layout or delivered != checked
                elif checked in names and (delivered not in names or options.operation == "verify"):
                    if matches(source, zf.read(checked), raw):
                        checked_layout.append(checked)
                    else:
                        problems.append(
                            f"{checked} inside kicad_project.zip differs from the checked source"
                        )
                elif delivered in names:
                    problems.append(
                        f"{delivered} inside kicad_project.zip differs from the checked source"
                    )
                elif _folded_into_shipped_model(
                    delivered, raw, board_member, names, zf, layout.member_bytes(source, raw)
                ):
                    # Identical bytes under two project paths ship once under
                    # ``3dmodels/``; both refs resolve to that single body (#7688).
                    delivered_layout = delivered_layout or delivered != checked
                else:
                    problems.append(f"{delivered} is absent from kicad_project.zip")
                    missing_members.append(delivered)
            problems.extend(
                _bundled_model_problems(
                    names,
                    board_member,
                    zf.read(board_member) if board_member in names else None,
                    bindings,
                    left_as_written,
                )
            )
            bodies = {
                name: zf.read(name)
                for name in names
                if PurePosixPath(name).suffix.lower() in MODEL_SUFFIXES
                or name.endswith(".meta.json")
            }
            problems.extend(
                f"{name} inside kicad_project.zip is an excluded EasyEDA/LCSC body ({reason})"
                for name, reason in sorted(excluded_archive_members(bodies).items())
            )
            if checked_layout and (delivered_layout or options.operation == "generate"):
                problems.append(
                    "kicad_project.zip keeps checked file names instead of forming the "
                    f"{layout.identity.name} project ({', '.join(checked_layout[:3])}); "
                    "regenerate the package"
                )
            if delivered_layout:
                extra = sorted(
                    layout.checked(source)
                    for source, delivered in layout.names.items()
                    if layout.checked(source) != delivered
                    and layout.checked(source) in names
                    and delivered in names
                )
                if extra:
                    problems.append(
                        f"kicad_project.zip also contains checked file names beside the "
                        f"delivered {layout.identity.name} project ({', '.join(extra)}); "
                        "regenerate the package"
                    )
            if delivered_layout and layout.record is not None:
                record = layout.record_name
                if record not in names:
                    problems.append(f"{record} is absent from kicad_project.zip")
                elif zf.read(record) != layout.record:
                    problems.append(
                        f"{record} inside kicad_project.zip does not match the checked sources"
                    )
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        problems.append(f"Project provenance could not be verified: {exc}")
    if (
        missing_members
        and len(problems) == len(missing_members)
        and all(_is_project_local_library_member(m) for m in missing_members)
    ):
        problems.append(_PROJECT_LIB_REEXPORT_HINT)
    return problems


def _folded_into_shipped_model(
    delivered: str,
    raw: bytes,
    board_member: str,
    names: Sequence[str],
    zf: zipfile.ZipFile,
    expected: bytes,
) -> bool:
    """Whether a missing ``3dmodels/`` member's bytes ship under another model name (#7688).

    The bundle ships identical bodies once, so a second project path holding
    the same bytes has no member of its own. Only a member under the delivered
    board's ``3dmodels/`` folder is folded, and only into one with equal bytes.
    """
    from kicad_tools.export.project_models import MODELS_DIR

    prefix = (PurePosixPath(board_member).parent / MODELS_DIR).as_posix() + "/"
    if not delivered.startswith(prefix):
        return False
    return any(name.startswith(prefix) and zf.read(name) in (raw, expected) for name in names)


def _bundled_model_problems(
    names: Sequence[str],
    board_member: str,
    archived: bytes | None,
    bindings: Sequence[Mapping[str, Any]] | None,
    left_as_written: Collection[str] = frozenset(),
) -> list[str]:
    """The packaged board and its ``3dmodels/`` members must agree (Issue #7688).

    Every ref the packaging rewrote must have its body in the archive, and a
    body in the archive that no model references was not shipped by the
    packaging.  Checked without resolving a model library, so it holds on any
    host.  A board that bundles nothing, and ships none, adds no check.

    A ref the export left as written (*left_as_written*: the original spellings
    its manifest records as dangling or excluded) may sit at a ``3dmodels/``
    location without a body; only a member some recorded binding promises must
    exist.
    """
    from kicad_tools.export.project_models import (
        BUNDLED_PREFIX,
        MODELS_DIR,
        is_model_notice,
        restore_bundled_model_refs,
    )

    if archived is None:
        return []
    restored = restore_bundled_model_refs(archived, bindings)
    prefix = (PurePosixPath(board_member).parent / MODELS_DIR).as_posix()
    shipped = {name[len(prefix) + 1 :] for name in names if name.startswith(prefix + "/")}
    if not shipped and not restored.referenced:
        return []
    promised = {
        str(b.get("member", "")).removeprefix(MODELS_DIR + "/")
        for b in bindings or ()
        if isinstance(b, Mapping)
    }
    unshipped = {
        name
        for name in restored.referenced - shipped
        if name in promised or BUNDLED_PREFIX + name not in left_as_written
    }
    problems = [
        f"{board_member} references {prefix}/{name}, which is absent from kicad_project.zip"
        for name in sorted(unshipped)
    ]
    problems += [
        f"{prefix}/{member} inside kicad_project.zip is referenced by no model in {board_member}"
        for member in sorted(shipped - restored.referenced)
        if not is_model_notice(member)
    ]
    return problems


def _archive_reinforcement_source(options: ReadinessOptions) -> Path | None:
    """The selected PCB's wire inventory, within its project boundary."""
    from kicad_tools.pcb.reinforcement_sidecar import sidecar_path

    path = sidecar_path(options.pcb)
    if not path.is_file():
        return None
    if not path.resolve().is_relative_to(options.root):
        raise ValueError(f"Reinforcement record {path} resolves outside {options.root}")
    return path


def _archive_current_paths_source(options: ReadinessOptions) -> Path | None:
    """Use the check gate's selection within the declared project boundary."""
    path = _cleanup_current_paths_sidecar(options)
    if path is not None:
        if not path.resolve().is_relative_to(options.root):
            raise ValueError(f"Current paths {path} resolves outside {options.root}")
        if not path.is_file():
            raise ValueError(f"Current paths {path} is not a file")
    return path


def _explicit_current_paths_arg(args: Sequence[str]) -> tuple[int, Path] | None:
    """Locate the effective explicit filename in either argparse spelling."""
    for index in reversed(range(len(args))):
        if index and args[index - 1] == "--current-paths":
            return index, Path(args[index]).resolve()
        if args[index].startswith("--current-paths="):
            return index, Path(args[index].removeprefix("--current-paths=")).resolve()
    return None


def _map_explicit_current_paths(
    args: Sequence[str], map_path: Callable[[Path], Path]
) -> tuple[str, ...]:
    explicit = _explicit_current_paths_arg(args)
    if explicit is None:
        return tuple(args)
    index, path = explicit
    prefix = "--current-paths=" if args[index].startswith("--current-paths=") else ""
    return (*args[:index], prefix + str(map_path(path)), *args[index + 1 :])


def _cleanup_current_paths_sidecar(options: ReadinessOptions) -> Path | None:
    """The current-paths sidecar the check gate would load, for prune (#9747).

    Honours an explicit ``--current-paths``/``--no-current-paths`` in
    ``options.check_args`` exactly as Gate 1's ``kct check`` would (explicit
    wins, resolved against the cwd like the check parser does); otherwise
    auto-discovers the sidecar next to the staged board the same way.  The
    cleanup's prune step then applies the declared-current width test with
    the same declarations the very next gate audits.
    """
    explicit = _explicit_current_paths_arg(options.check_args)
    if explicit is not None:
        return explicit[1]
    if "--no-current-paths" in options.check_args:
        return None
    from kicad_tools.router.current_paths import discover_current_paths_sidecar

    return discover_current_paths_sidecar(options.pcb)


def _cleanup_prune_step(options: ReadinessOptions) -> dict[str, Any]:
    """``kct pcb prune`` step: DRC-verified, applied only when verified."""
    from kicad_tools.pcb_prune import DEFAULT_WIDE_MM, current_path_declarations, prune_board

    # Issue #9747: prune with the declarations Gate 1's `kct check` loads.
    # A malformed sidecar raises and is recorded as a failed prune step by
    # the caller (`kct check` itself only warns on an auto-discovered one,
    # but here the very next gate audits against those declarations).
    sidecar = _cleanup_current_paths_sidecar(options)
    declared_nets: set[str] | None = None
    required_widths: dict[str, dict[str, float]] = {}
    specs: list = []
    if sidecar is not None:
        try:
            specs, declared_nets, required_widths = current_path_declarations(options.pcb, sidecar)
        except Exception as exc:
            raise RuntimeError(f"current-paths sidecar {sidecar}: {exc}") from exc
    pruned, result = prune_board(
        options.pcb,
        project=options.project,
        declared_nets=declared_nets,
        required_widths=required_widths,
        current_paths=specs,
        # Net-relative mode when declarations apply, matching a plain
        # `kct pcb prune --current-paths ...` (whose --wide defaults to
        # net-relative); without declarations the historical absolute 0.5 mm.
        wide=None if declared_nets else DEFAULT_WIDE_MM,
    )
    if result.accepted and not result.drc_verified:
        return {"status": "not-applied", "detail": result.drc_note, "segments_removed": 0}
    if result.accepted:
        pruned.save(str(options.pcb))
    return {
        "status": "applied",
        "segments_removed": result.stats.get("segments_removed", 0),
        "ends_snapped": result.stats.get("ends_snapped", 0),
    }


def _cleanup_optimize_step(options: ReadinessOptions) -> dict[str, Any]:
    """``kct optimize-traces --drc-aware`` step (layers/copper read from the board)."""
    import contextlib
    import io

    from kicad_tools.cli import optimize_cmd

    argv = [
        str(options.pcb),
        "--drc-aware",
        "--mfr",
        options.manufacturer,
        "--format",
        "json",
    ]
    if options.project is not None:
        argv += ["--project", str(options.project)]
    if options.hv_voltage_map is not None:
        argv += ["--voltage-map", str(options.hv_voltage_map)]
        if options.hv_standard:
            argv += ["--creepage-standard", options.hv_standard]
        if options.hv_pollution_degree is not None:
            argv += ["--pollution-degree", str(options.hv_pollution_degree)]
        argv += ["--material-group", options.hv_material_group]
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = optimize_cmd.main(argv)
    try:
        doc = json.loads(out.getvalue())
    except ValueError:
        doc = {}
    if rc != 0:
        detail = doc.get("error") or err.getvalue().strip() or f"exit {rc}"
        return {"status": "failed", "detail": str(detail)}
    stats = doc.get("stats", {}) if isinstance(doc, dict) else {}
    return {
        "status": "applied",
        "segments_before": stats.get("segments_before", 0),
        "segments_after": stats.get("segments_after", 0),
        "corners_before": stats.get("corners_before", 0),
        "corners_after": stats.get("corners_after", 0),
        "layers": doc.get("layers") if isinstance(doc, dict) else None,
        "copper_oz": doc.get("copper_oz") if isinstance(doc, dict) else None,
    }


def _cleanup_redundant_step(options: ReadinessOptions) -> dict[str, Any]:
    """``kct fix-drc --only redundant-copper`` step (Issue #10667).

    Repair covered tracks, staircases and detours before prune can split a
    covering track at a tap. Check each edit on the saved, refilled board
    with the mask assessment and native DRC. Restore edits that fail.

    A board with no targeted findings records a skip after one rule run.
    Each verified repair round needs a mask assessment and native DRC.
    Its exit status is not the verdict: ``fix-drc`` exits 2 on a board with
    any warning outside the category, so the step reads its JSON instead.
    """
    import contextlib
    import io

    from kicad_tools.cli import fix_drc_cmd
    from kicad_tools.drc.repair_redundant_copper import REPAIRED_RULES
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.checker import DRCChecker

    pcb = PCB.load(str(options.pcb))
    checker = DRCChecker(
        pcb,
        manufacturer=options.manufacturer,
        layers=len(pcb.copper_layers),
        warn_on_inactive_skew_rules=False,
    )
    findings = [
        v
        for v in checker.redundant_copper_rule().check(pcb, checker.design_rules).violations
        if v.rule_id in REPAIRED_RULES
    ]
    if not findings:
        return {"status": "not-needed", "findings": 0}

    argv = [
        str(options.pcb),
        "--only",
        "redundant-copper",
        "--mfr",
        options.manufacturer,
        "--format",
        "json",
    ]
    out, err = io.StringIO(), io.StringIO()
    print(f"  copper_cleanup: verifying {len(findings)} redundant-copper edit(s) ...")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fix_drc_cmd.main(argv)
    try:
        doc = json.loads(out.getvalue())
    except ValueError:
        doc = {}
    block = doc.get("redundant_copper") if isinstance(doc, dict) else None
    if rc not in (0, 1, 2) or not isinstance(block, dict):
        detail = (err.getvalue().strip() or out.getvalue().strip())[-300:] or f"exit {rc}"
        return {"status": "failed", "findings": len(findings), "detail": detail}
    unrepaired = block.get("unrepaired") or []
    record: dict[str, Any] = {
        "findings": len(findings),
        "repaired": block.get("repaired", 0),
        "unrepaired": len(unrepaired),
    }
    if unrepaired:
        reasons: dict[str, int] = {}
        for item in unrepaired:
            reasons[str(item.get("reason"))] = reasons.get(str(item.get("reason")), 0) + 1
        record["status"] = "partial"
        record["detail"] = ", ".join(f"{k}={v}" for k, v in sorted(reasons.items()))
        return record
    record["status"] = "applied"
    return record


def _copper_cleanup(options: ReadinessOptions) -> dict[str, Any]:
    """Run (generate) or count (verify) the copper cleanup.

    Dedupe first (#8218), repair redundant copper (#10667), then prune and
    optimize traces (#8633). The repair needs the original covering tracks.
    Prune and optimize run under the trace-quality guard. The later gates
    check the cleaned board with native DRC after refill and a creepage
    census (#8632). Each step records its counts or the reason it skipped.
    """
    if options.skip_cleanup:
        return {"copper_cleanup": "skipped"}
    from kicad_tools.schema.pcb import PCB

    try:
        pcb = PCB.load(str(options.pcb))
    except Exception as exc:  # unparseable board: the check gates will fail it
        return {
            "copper_cleanup": "unavailable",
            "removed": {"segments": 0, "vias": 0},
            "detail": str(exc),
        }
    stats = pcb.dedupe_copper()
    removed = {"segments": stats["segments"], "vias": stats["vias"]}
    if options.operation != "generate":
        return {"copper_cleanup": "verify-count-only", "removed": removed}
    if stats["segments"] or stats["vias"]:
        pcb.save(str(options.pcb))
    steps: dict[str, Any] = {"dedupe": {"status": "applied", **removed}}
    for name, step, guarded in (
        ("redundant_copper", _cleanup_redundant_step, False),
        ("prune", _cleanup_prune_step, True),
        ("optimize_traces", _cleanup_optimize_step, True),
    ):
        try:
            # The repair verifies its own edits. Guard the following passes
            # against introducing sharp corners or redundant copper (#10667).
            steps[name] = _guarded_cleanup_step(options, step) if guarded else step(options)
        except Exception as exc:  # recorded; the trace-quality gate still judges the board
            steps[name] = {"status": "failed", "detail": str(exc)}
    return {"copper_cleanup": "applied", "removed": removed, "steps": steps}


def _avoidable_copper(
    pcb_path: Path, manufacturer: str
) -> tuple[frozenset[tuple[Any, ...]], Counter[tuple[Any, ...]]] | None:
    """Identify sharp-corner sites and redundant-copper findings under the project's rules."""
    try:
        from kicad_tools.cli.check_cmd import build_check_rule_set
        from kicad_tools.schema.pcb import PCB
        from kicad_tools.validate.rules.sharp_trace_corner import SharpTraceCornerRule

        pcb = PCB.load(pcb_path)
        checker = build_check_rule_set(pcb_path, manufacturer=manufacturer, pcb=pcb).checker
        sharp = SharpTraceCornerRule().check(pcb, checker.design_rules)
        redundant = checker.redundant_copper_rule().check(pcb, checker.design_rules)
    except Exception:  # noqa: BLE001 - an unreadable board is the gates' to report
        return None
    sharp_sites = frozenset(
        (
            tuple(sorted(v.nets)),
            v.layer or "",
            round(v.location[0], 2) if v.location is not None else None,
            round(v.location[1], 2) if v.location is not None else None,
        )
        for v in sharp.violations
        if v.rule_id == "sharp_trace_corner"
    )
    redundant_sites = Counter(
        (v.key, tuple(sorted(v.witnesses)), tuple(round(n, 2) for n in (v.location or ())))
        for v in redundant.violations
        if v.rule_id.startswith("redundant_copper")
    )
    return sharp_sites, redundant_sites


def _guarded_cleanup_step(
    options: ReadinessOptions, step: Callable[[ReadinessOptions], dict]
) -> dict:
    """Run a cleanup step and keep it only when it adds no such finding.

    ``kct pcb prune`` and ``kct optimize-traces --drc-aware`` verify their
    edits with native DRC, which does not see an explicit acute junction or a
    split-off stub: on the repaired Board 03 the two passes together leave 21
    new ``sharp_trace_corner`` findings and 20 new avoidable-copper ones
    (Issue #10667).  The board before the step is put back when that happens,
    and the step is recorded as ``not-applied`` with what it would have added.
    """
    pcb_path = Path(options.pcb)
    before = _avoidable_copper(pcb_path, options.manufacturer)
    if before is None:
        return step(options)
    snapshot = pcb_path.read_bytes()
    record = step(options)
    if record.get("status") != "applied":
        return record
    after = _avoidable_copper(pcb_path, options.manufacturer)
    if after is not None:
        new_sharp = len(after[0] - before[0])
        new_redundant = (after[1] - before[1]).total()
        if new_sharp or new_redundant:
            pcb_path.write_bytes(snapshot)
            added = ", ".join(
                f"{count} {label}"
                for count, label in (
                    (new_sharp, "sharp_trace_corner"),
                    (new_redundant, "redundant_copper"),
                )
                if count
            )
            return {
                "status": "not-applied",
                "detail": f"would introduce {added} finding(s)",
                **{k: v for k, v in record.items() if k != "status"},
            }
    return record


def _assembly_prep(options: ReadinessOptions) -> dict[str, str]:
    """Run (generate) or record (verify) fiducial + board-ID placement.

    Mirrors :func:`_copper_cleanup`: runs before any hashing/refill so the
    checks judge the finished board; ``verify`` never touches the board; an
    opt-out or a failed placement is recorded, never silent (Issue #8532).
    """
    import contextlib
    import io

    record: dict[str, str] = {}
    for key, skipped, flag in (
        ("fiducials", options.skip_fiducials, "--skip-fiducials"),
        ("board_info", options.skip_board_info, "--skip-board-info"),
    ):
        if skipped:
            record[key] = f"skipped ({flag})"
        elif options.operation != "generate":
            record[key] = "verify-not-modified"
        else:
            from kicad_tools.cli.pcb_add_board_info import run_add_board_info
            from kicad_tools.cli.pcb_add_fiducials import run_add_fiducials

            sink = io.StringIO()
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                if key == "fiducials":
                    rc = run_add_fiducials(options.pcb, sides="populated")
                else:
                    rc = run_add_board_info(options.pcb, auto=True)
            if rc == 0:
                record[key] = "applied"
            else:
                detail = " ".join(sink.getvalue().split())[:200]
                record[key] = f"failed: {detail}"
    return record


def _write_readme(
    options: ReadinessOptions,
    warning_counts: dict[str, int],
    tht_refs: Sequence[str],
    tht_assembled: Sequence[str] = (),
) -> Path:
    """Gate 7 — the human-facing bundle index."""
    lines = [
        f"Manufacturing package for {options.pcb.name}",
        "",
        f"Fabrication tier : {options.manufacturer}",
        f"Mode             : {options.mode}",
        f"Generated        : {options.checked_at or _iso_now()}",
        "",
    ]
    if options.assembly:
        from kicad_tools.export.rotation_overrides import placement_preview_instructions

        lines.append("Assembly package: BOM and CPL are included.")
        lines.extend(placement_preview_instructions(options.manufacturer))
    else:
        lines.append("Bare-board package: BOM and CPL are intentionally absent.")
    lines.extend(["", "Contents", "--------"])
    for path in _bundle_files(options.output_dir, exclude=("README.txt",)):
        lines.append(f"  {path.relative_to(options.output_dir).as_posix()}")

    lines.extend(["", "Hand-solder / through-hole items", "--------------------------------"])
    if not options.assembly:
        lines.append("  n/a (bare-board order; no assembly performed)")
    elif tht_refs:
        lines.append(
            "  The following parts are EXCLUDED from the SMT CPL and must be hand-soldered:"
        )
        lines.append(f"  {', '.join(tht_refs)}")
    elif tht_assembled:
        lines.append(
            "  The following through-hole parts are INCLUDED in the CPL and BOM "
            "for fab assembly (flag for procurement review):"
        )
        lines.append(f"  {', '.join(tht_assembled)}")
    else:
        lines.append("  none (every placed part is SMT)")

    lines.extend(["", "Warning review (per rule)", "-------------------------"])
    if warning_counts:
        for rule, count in warning_counts.items():
            lines.append(f"  {rule}: {count}")
    else:
        lines.append("  no warnings reported")
    acked = sorted(options.ack_warnings & set(warning_counts))
    assembly_affecting = {
        rule: count
        for rule, count in warning_counts.items()
        if count and rule in ASSEMBLY_AFFECTING_RULES
    }
    if not assembly_affecting:
        lines.append("  All assembly-affecting warning counts are zero.")
    for rule in acked:
        lines.append(
            f"  ACCEPTED RISK: {rule} ({warning_counts[rule]} warning(s)) "
            "explicitly acknowledged via --ack-warnings."
        )
    for rule, reason in sorted(options.ack_trace_quality.items()):
        if warning_counts.get(rule):
            lines.append(
                f"  ACCEPTED RISK: {rule} ({warning_counts[rule]} warning(s)) trace quality "
                f"acknowledged: {reason}"
            )
    base = options.baseline_record
    if base is not None:
        lines.extend(
            ["", "Warnings introduced since baseline", "----------------------------------"]
        )
        if not base["introduced"]:
            lines.append("  none")
        for rule, n in base["introduced"].items():
            tag = "assembly-affecting" if rule in ASSEMBLY_AFFECTING_RULES else "advisory"
            lines.append(
                f"  {rule}: +{n} ({base['previous_counts'].get(rule, 0)} -> "
                f"{warning_counts.get(rule, 0)}) [{tag}]"
            )
    record = options.cleanup_record
    if record is not None:
        lines.extend(["", "Copper cleanup", "--------------"])
        if record["copper_cleanup"] == "skipped":
            lines.append("  copper_cleanup: skipped (--skip-cleanup)")
        else:
            removed = record["removed"]
            lines.append(
                f"  copper_cleanup: {record['copper_cleanup']}; exact-duplicate copper "
                f"removed: {removed['segments']} segment(s), {removed['vias']} via(s)"
            )
            for name, step in record.get("steps", {}).items():
                detail = ", ".join(f"{k}={v}" for k, v in step.items() if k != "status")
                lines.append(
                    f"  step {name}: {step.get('status')}" + (f" ({detail})" if detail else "")
                )
    if options.assembly:
        from kicad_tools.export.preflight import describe_lookup_sources

        _, stock_record, _ = _stock_evaluation(options, _recorded_stock_check(options))
        if stock_record is not None:
            lines.extend(["", "LCSC stock order", "----------------"])
            lines.append(f"  order size: {stock_record['order_boards']} board(s)")
            covered_ids = stock_record["inventory_covered"]
            if covered_ids:
                lines.append(
                    "  held in operator inventory, not stock-verified: " + ", ".join(covered_ids)
                )
            else:
                lines.append("  no parts declared as held in operator inventory")
            recorded = describe_lookup_sources(stock_record.get("sources"))
            if recorded:
                lines.append(f"  parts data sources: {recorded}")
            lines.append(f"  stock check {stock_record['status']}: {stock_record['message']}")
    prep = options.assembly_prep_record
    if prep is not None:
        lines.extend(["", "Assembly prep", "-------------"])
        for key in ("fiducials", "board_info"):
            lines.append(f"  {key}: {prep[key]}")
    deviation = _declared_reference_height_deviation(options)
    lines.extend(["", "Accepted-risk waivers", "---------------------"])
    if acked:
        lines.append(f"  see the {len(acked)} line(s) above")
    if deviation is not None:
        lines.append(
            f"  DECLARED DEVIATION: reference designators may be as small as "
            f"{deviation['declared_min_height_mm']:g} mm (fab floor "
            f"{deviation['fab_min_height_mm']:g} mm) per project.kct "
            "silkscreen_min_reference_height_mm; labels keep the fab floor."
        )
    for entry in options.known_issues:
        lines.append(f"  #{entry['issue']} [{entry['kind']}] {entry['summary']}")
    if not acked and not options.known_issues and deviation is None:
        lines.append("  no accepted-risk waivers")
    lines.append("")

    readme = options.output_dir / "README.txt"
    readme.write_text("\n".join(lines))
    return readme


def _verify_finished_artifacts(options: ReadinessOptions) -> CheckOutcome:
    """Check retained contents and their identities without regenerating any file."""
    from kicad_tools.export.manufacturing import verify_manifest

    manifest = options.output_dir / "manifest.json"
    try:
        problems = verify_manifest(manifest)
    except (OSError, ValueError, TypeError) as exc:
        problems = [f"manifest is unreadable: {exc}"]
    data = _read_json(manifest)
    files = data.get("files", {})
    if not isinstance(files, dict) or not files:
        problems.append("finished manifest has no file inventory")
        files = {}
    actual = {
        p.relative_to(options.output_dir).as_posix()
        for p in _bundle_files(options.output_dir, exclude=("manifest.json",))
    }
    if set(files) != actual:
        problems.append("manifest does not cover exactly the finished package")
    if "README.txt" not in actual:
        problems.append("finished package has no assembly/fabrication instructions")
    problems.extend(_verify_project_provenance(options))
    problems.extend(_verify_cpl_rotations(options))
    for name, info in files.items():
        if (
            not isinstance(info, dict)
            or not isinstance(info.get("sha256"), str)
            or len(info["sha256"]) != 64
            or not isinstance(info.get("size"), int)
        ):
            problems.append(f"{name}: manifest lacks explicit SHA256 and size")
    try:
        with zipfile.ZipFile(options.output_dir / "gerbers" / "gerbers.zip") as zf:
            gerber_names = zf.namelist()
            if not any(
                re.search(r"\.(?:gbr|gtl|gbl|g[0-9]+)$", name.lower()) for name in gerber_names
            ) or not any(name.lower().endswith((".drl", ".xln")) for name in gerber_names):
                problems.append("fabrication archive lacks Gerber or drill files")
    except (OSError, zipfile.BadZipFile) as exc:
        problems.append(f"fabrication archive is unreadable: {exc}")
    if options.archive:
        archive = options.output_dir.parent / _ARCHIVE_NAME
        try:
            with zipfile.ZipFile(archive) as zf:
                expected = {
                    f"{options.output_dir.name}/{p.relative_to(options.output_dir).as_posix()}": p.read_bytes()
                    for p in _bundle_files(options.output_dir)
                }
                members = [info.filename for info in zf.infolist() if not info.is_dir()]
                flat = {
                    name.removeprefix(options.output_dir.name + "/"): data
                    for name, data in expected.items()
                }
                if set(members) == set(flat):
                    expected = flat
                if len(members) != len(set(members)) or set(members) != set(expected):
                    problems.append("outer archive inventory differs from finished package")
                elif any(zf.read(name) != content for name, content in expected.items()):
                    problems.append("outer archive bytes differ from finished package")
        except FileNotFoundError:
            problems.append(
                f"bundle has no {_ARCHIVE_NAME} next to {options.output_dir.name}/; "
                f"zip the bundle files beside it (flat or {options.output_dir.name}/-prefixed "
                f"members, byte-identical) or pass --no-archive; regenerate with "
                f"'kct readiness <board> --generate' only if kct readiness produced the bundle"
            )
        except (OSError, zipfile.BadZipFile) as exc:
            problems.append(f"outer archive is unreadable: {exc}")
    return CheckOutcome(
        "artifacts",
        FAILED if problems else PASSED,
        "; ".join(problems)
        if problems
        else (
            "Retained package manifest, source provenance and archive bytes verified."
            if options.archive
            else "Retained package manifest and source provenance verified; "
            "outer-archive comparison skipped (--no-archive)."
        ),
        blockers=[f"Finished manufacturing package: {problem}" for problem in problems],
    )


def _gate_artifacts(
    options: ReadinessOptions,
    engines: Engines,
    warning_counts: dict[str, int],
    tht_refs: Sequence[str],
    tht_assembled: Sequence[str] = (),
) -> CheckOutcome:
    """Gate 3/5/6/7/8 — export, drawings, README, full manifest, provenance."""
    from kicad_tools.export.manufacturing import verify_manifest

    if options.operation == "verify":
        return _verify_finished_artifacts(options)

    options.output_dir.mkdir(parents=True, exist_ok=True)
    export_args: tuple[Any, ...] = (
        options.pcb,
        options.manufacturer,
        options.output_dir,
        options.assembly,
    )
    export_kwargs: dict[str, Any] = {}
    if options.merge_lcsc_from is not None:
        export_kwargs["merge_lcsc_from"] = options.merge_lcsc_from
    if options.quantity is not None:
        export_kwargs["quantity"] = options.quantity
    if options.inventory_covered:
        export_kwargs["inventory_covered"] = options.inventory_covered
    if options.schematic is not None and options.schematic.is_file():
        export_kwargs["schematic"] = options.schematic
    if options.root != options.pcb.parent.resolve():
        export_kwargs["project_root"] = options.root
    if options.net_class_map is not None:
        export_kwargs["net_class_map"] = options.net_class_map
    run = engines.export(*export_args, **export_kwargs)
    if not run.ok:
        return CheckOutcome(
            name="artifacts",
            status=NOT_RUN,
            detail=f"kct export did not produce a bundle: {run.detail}",
            blockers=[f"Manufacturing export could not run ({run.detail})."],
        )
    try:
        models = _normalize_project_archive(options)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return CheckOutcome(
            name="artifacts",
            status=NOT_RUN,
            detail=f"could not collect project dependencies: {exc}",
            blockers=[f"Project dependencies could not be collected ({exc})."],
        )
    _record_model_bundle(options, models)

    problems: list[str] = []

    # Gate 5 — schematic PDF (full hierarchy).
    if options.schematic is None or not options.schematic.is_file():
        problems.append("no schematic source found; the schematic PDF cannot be produced")
    else:
        pdf = options.output_dir / "schematic.pdf"
        sch_run = engines.schematic_pdf(options.schematic, pdf)
        if not sch_run.ok:
            problems.append(f"schematic PDF not produced ({sch_run.detail})")

    # Gate 6 — assembly views, front and back.
    for name, layers in (
        ("assembly-front.pdf", ("F.Cu", "F.SilkS", "Edge.Cuts")),
        ("assembly-back.pdf", ("B.Cu", "B.SilkS", "Edge.Cuts")),
    ):
        pdf = options.output_dir / name
        pdf_run = engines.assembly_pdf(options.pcb, layers, pdf)
        if not pdf_run.ok:
            problems.append(f"{name} not produced ({pdf_run.detail})")

    readme_extra: list[str] = []
    if engines.package_extras is not None:
        try:
            readme_extra = list(engines.package_extras(options))
        except Exception as exc:
            problems.append(f"board package extras failed: {exc}")

    # Gate 7 — README, written before the manifest so it is checksummed.
    readme = _write_readme(options, warning_counts, tht_refs, tht_assembled)
    if readme_extra:
        readme.write_text(readme.read_text() + "\n".join(["", *readme_extra, ""]))

    # Gate 8 — the manifest must cover the finished directory, and be newest.
    manifest_path = _write_full_manifest(options, warning_counts)
    problems.extend(verify_manifest(manifest_path))

    manifest_files = set(_read_json(manifest_path).get("files", {}))
    on_disk = {
        p.relative_to(options.output_dir).as_posix()
        for p in _bundle_files(options.output_dir, exclude=("manifest.json",))
    }
    for missing in sorted(on_disk - manifest_files):
        problems.append(f"{missing}: present in the bundle but absent from the manifest")

    # Source provenance: the archived project must BE the checked design.
    problems.extend(_verify_project_provenance(options))

    if problems:
        return CheckOutcome(
            name="artifacts",
            status=FAILED,
            detail="; ".join(problems[:4]) + (" ..." if len(problems) > 4 else ""),
            blockers=[f"Manufacturing bundle is incomplete: {problem}" for problem in problems],
        )
    return CheckOutcome(
        name="artifacts",
        status=PASSED,
        detail=(
            f"Fresh {'assembly' if options.assembly else 'bare-board'} bundle of "
            f"{len(on_disk)} file(s); SHA256 integrity and source ZIP provenance verified."
        ),
    )


def _read_csv_rows(path: Path) -> tuple[list[str], list[list[str]]]:
    import csv

    with path.open(newline="") as handle:
        rows = [row for row in csv.reader(handle) if any(cell.strip() for cell in row)]
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _declared_bom_exemptions(
    options: ReadinessOptions,
) -> tuple[dict[str, tuple[str, str]], str | None]:
    """Refs the ``.kct`` spec declares deliberately non-LCSC (#8261, #8727).

    Reads the spec resolved from the original board (``options.bom_spec_file``),
    never from the staged candidate.  Returns ``(exemptions, note)``; *note* says
    why none apply (no spec / load failure) so a miss is never silent.
    """
    if options.bom_spec_error:
        return {}, options.bom_spec_error
    spec_file = options.bom_spec_file
    if spec_file is None:
        return {}, (
            f"no .kct spec found above {options.bom_spec_searched or options.board_dir}; "
            "exemptions not applied"
        )
    try:
        from kicad_tools.export.bom_spec_overlay import declared_exemptions
        from kicad_tools.spec.parser import load_spec

        entries = load_spec(spec_file).bom_entries
        return (declared_exemptions(entries) if entries else {}), None
    except Exception as exc:
        logger.warning("Spec exemption lookup failed for %s: %s", spec_file, exc)
        return {}, f"spec {spec_file} failed to load ({exc}); exemptions not applied"


def _recorded_stock_check(options: ReadinessOptions) -> dict[str, Any] | None:
    """The ``bom_lcsc_stock`` entry recorded in the bundle's ``manifest.json``."""
    return next(
        (
            entry
            for entry in _read_json(options.output_dir / "manifest.json").get("preflight") or []
            if isinstance(entry, dict) and entry.get("name") == "bom_lcsc_stock"
        ),
        None,
    )


def _stock_evaluation(
    options: ReadinessOptions, entry: dict[str, Any] | None
) -> tuple[Any, dict[str, Any] | None, str | None]:
    """Re-judge the recorded stock data at the effective quantity / coverage (#8807).

    Returns ``(result, record, refusal)``.  ``result`` is ``None`` for a legacy
    bundle whose entry carries no per-part ``data`` (its recorded verdict then
    stands).  ``refusal`` is set when ``--quantity`` / ``--inventory-covered``
    cannot be honoured because that data is missing -- never a silent pass.
    """
    from kicad_tools.export.preflight import PreflightConfig, evaluate_lcsc_stock

    default_boards = PreflightConfig.order_boards
    data = entry.get("data") if isinstance(entry, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("parts"), list):
        wants = (options.quantity not in (None, default_boards)) or bool(options.inventory_covered)
        if wants:
            return (
                None,
                None,
                "this bundle's manifest has no per-part stock data to re-evaluate "
                f"(older bundle); regenerate it with `kct readiness {options.board_dir} "
                "--generate --quantity/--inventory-covered ...`",
            )
        return None, None, None
    boards = options.quantity or int(data.get("order_boards") or default_boards)
    covered = (
        options.inventory_covered
        if options.inventory_covered is not None
        else frozenset(data.get("inventory_covered") or [])
    )
    result = evaluate_lcsc_stock(data, boards, covered, bool(data.get("strict")))
    record = {
        "order_boards": boards,
        "inventory_covered": sorted(covered),
        "status": result.status,
        "message": result.message,
        "details": result.details,
    }
    sources = data.get("sources")
    if isinstance(sources, dict):
        # Where the producer's lookups reached (issue #10386).  Verification
        # carries the record forward; it never re-derives it from this host.
        record["sources"] = dict(sources)
    return result, record, None


#: Recorded states of the offline-catalog lookup in which the catalog's
#: contents were never searched.  Every assigned number a source did not
#: settle is then "unverified" for a reason about the host, not the board.
_CATALOG_HOST_GAPS = ("missing", "unreadable")


def _recorded_catalog_gap(stock_record: dict[str, Any] | None) -> str | None:
    """Why the recorded stock check could not consult the offline catalog.

    ``sources.offline_catalog`` is ``missing`` or ``unreadable`` when the
    lookups behind the bundle never reached a usable catalog (issue #10386);
    that describes the generating host, so it must not become evidence
    (issue #10646).  ``hit`` and ``miss`` mean the catalog was searched -- a
    miss is an honest result about the part -- and a record without
    ``sources`` (written before #10386) makes no claim either way.
    """
    if not isinstance(stock_record, dict):
        return None
    sources = stock_record.get("sources")
    if not isinstance(sources, dict):
        return None
    from kicad_tools.export.preflight import LOOKUP_SOURCE_CATALOG, describe_lookup_sources

    state = sources.get(LOOKUP_SOURCE_CATALOG)
    if state not in _CATALOG_HOST_GAPS:
        return None
    return describe_lookup_sources({LOOKUP_SOURCE_CATALOG: state})


def _catalog_refusal(options: ReadinessOptions, gap: str) -> str:
    from kicad_tools.parts.jlcparts_catalog import CATALOG_FILENAME, get_catalog_path

    try:
        location = str(get_catalog_path())
    except OSError:  # pragma: no cover - unwritable cache directory
        location = f"the cache directory, as {CATALOG_FILENAME}"
    if options.operation == "verify":
        return (
            "this package's LCSC stock lookups ran without a usable offline parts "
            f"catalog ({gap}). --verify keeps that record; it does not re-derive it from "
            "this host, so the package's procurement evidence describes the host that "
            "produced it, not the board. Regenerate it with `kct readiness <board> "
            "--generate` on a host that has the catalog (`kct parts sync-catalog` "
            f"downloads it to {location})."
        )
    return (
        "the bundle's LCSC stock lookups ran without a usable offline parts catalog "
        f"({gap}), so its procurement evidence would describe this host rather than the "
        "board. Run `kct parts sync-catalog` to download the catalog to "
        f"{location}, then rerun `kct readiness <board> --generate`."
    )


def _require_recorded_catalog(
    options: ReadinessOptions, stock_record: dict[str, Any] | None
) -> None:
    """Refuse to publish a stock check the offline catalog never had a say in."""
    gap = _recorded_catalog_gap(stock_record)
    if gap is not None:
        raise EvidenceEnvironmentError(_catalog_refusal(options, gap))


def _gate_bom(
    options: ReadinessOptions,
    engines: Engines,
    tht_refs: Sequence[str],
    tht_assembled: Sequence[str] = (),
) -> CheckOutcome:
    """Gate 4 — procurement identity (assembly) / explicit no-claim (pcb_only)."""
    if not options.assembly:
        return CheckOutcome(
            name="bom",
            status=PASSED,
            detail="PCB-only fabrication; assembly not included.",
        )

    bom = next(iter(sorted(options.output_dir.glob("bom*.csv"))), None)
    if bom is None:
        return CheckOutcome(
            name="bom",
            status=NOT_RUN,
            detail="No BOM was produced for an assembly package.",
            blockers=["Assembly mode requires a BOM; none was produced."],
        )
    header, rows = _read_csv_rows(bom)
    lowered = [column.strip().lower() for column in header]
    part_index = next(
        (lowered.index(name) for name in PART_ID_COLUMNS if name in lowered),
        None,
    )
    if part_index is None:
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=f"{bom.name} has no procurement-identifier column.",
            blockers=[
                f"{bom.name} carries no procurement-identifier column; the "
                "part-number matcher did not run (see #4104)."
            ],
        )
    designator_index = next(
        (lowered.index(name) for name in ("designator", "designators", "reference", "references")),
        None,
    )

    declared, spec_note = _declared_bom_exemptions(options)
    exempt_seen: dict[str, tuple[str, str]] = {}
    exempt_lines = 0
    unresolved: list[str] = []
    for index, row in enumerate(rows):
        value = row[part_index].strip() if part_index < len(row) else ""
        if value.lower() in PLACEHOLDER_PART_IDS:
            label = (
                row[designator_index].strip()
                if designator_index is not None and designator_index < len(row)
                else f"row {index + 2}"
            )
            refs = [r for r in re.split(r"[,\s]+", label) if r]
            if declared and refs and all(r in declared for r in refs):
                # Every ref on this line is a declared, deliberate non-LCSC part (#8727).
                exempt_seen.update({r: declared[r] for r in refs})
                exempt_lines += 1
                continue
            unresolved.append(label or f"row {index + 2}")

    if rows and len(unresolved) + exempt_lines == len(rows) and len(rows) > 1 + exempt_lines:
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=(
                f"{bom.name}: every one of {len(rows)} line(s) has an empty "
                "procurement identifier — the matcher is broken, not the parts exotic."
            ),
            blockers=[
                "BOM part-number resolution machinery is unavailable (the entire "
                "column is empty); refusing to call an unpopulated BOM resolved (#4104)."
            ],
        )
    if unresolved:
        shown = ", ".join(unresolved[:8]) + (" ..." if len(unresolved) > 8 else "")
        hint = ""
        if options.operation == "generate" and options.merge_lcsc_from is None:
            hint = (
                " No --merge-lcsc-from source was supplied, so no existing BOM was merged (#8762)."
            )
        note = f" ({spec_note})" if spec_note else ""
        if spec_note:
            logger.warning("bom gate: %s", spec_note)
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=f"{len(unresolved)} BOM line(s) lack a procurement identifier: {shown}{note}.",
            blockers=[
                f"{len(unresolved)} BOM line(s) require human part selection: {shown}{note}.{hint}"
            ],
        )

    manual = options.output_dir / "manual-assembly-bom.csv"
    if manual.is_file():
        try:

            def references(path: Path) -> set[str]:
                columns, entries = _read_csv_rows(path)
                names = [column.strip().lower() for column in columns]
                index = next(
                    (
                        names.index(name)
                        for name in ("designator", "designators", "reference", "references")
                        if name in names
                    ),
                    None,
                )
                if index is None:
                    raise ValueError(f"{path.name} has no designator column")
                return {
                    ref
                    for row in entries
                    for ref in re.split(r"[,;\s]+", row[index].strip())
                    if ref
                }

            manual_refs = references(manual)
            overlap = manual_refs & references(bom)
            for placement in options.output_dir.glob("cpl*.csv"):
                overlap |= manual_refs & references(placement)
            if overlap:
                raise ValueError(
                    f"manual assembly parts also occur in SMT BOM/CPL: {', '.join(sorted(overlap))}"
                )
        except (ValueError, IndexError, OSError) as exc:
            return CheckOutcome("bom", FAILED, str(exc), blockers=[str(exc)])

    cpl = next(iter(sorted(options.output_dir.glob("cpl*.csv"))), None)
    if cpl is None:
        return CheckOutcome(
            name="bom",
            status=NOT_RUN,
            detail="No CPL was produced for an assembly package.",
            blockers=["Assembly mode requires a CPL; none was produced."],
        )
    cpl_header, cpl_rows = _read_csv_rows(cpl)
    cpl_lowered = [column.strip().lower() for column in cpl_header]
    cpl_ref_index = next(
        (
            cpl_lowered.index(name)
            for name in ("designator", "reference", "ref")
            if name in cpl_lowered
        ),
        0,
    )
    placed = {
        row[cpl_ref_index].strip()
        for row in cpl_rows
        if cpl_ref_index < len(row) and row[cpl_ref_index].strip()
    }
    leaked = sorted(placed & set(tht_refs))
    if leaked and not options.include_tht:
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=f"CPL lists through-hole parts the SMT line cannot place: {', '.join(leaked)}.",
            blockers=[
                "CPL includes through-hole parts "
                f"({', '.join(leaked)}) that must be hand-soldered; exclude them "
                "or pass --include-tht deliberately."
            ],
        )

    readme = options.output_dir / "README.txt"
    readme_text = readme.read_text() if readme.is_file() else ""
    missing_instructions = [ref for ref in tht_refs if ref not in readme_text]
    if tht_refs and missing_instructions and not options.include_tht:
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=(
                "Manual through-hole parts are not named in the bundle README: "
                f"{', '.join(missing_instructions)}."
            ),
            blockers=[
                "Through-hole parts excluded from the CPL are not documented as "
                f"hand-solder items: {', '.join(missing_instructions)}."
            ],
        )

    # The bundle's own preflight recorded whether each assigned LCSC part
    # matches its row's value/package (issue #7166).  Export runs with
    # strict_preflight off, so a FAIL there only became an export warning;
    # this gate is where it must block.  Reading the recorded result keeps
    # the blocker named and works the same in attempt and --verify modes.
    part_check = next(
        (
            entry
            for entry in _read_json(options.output_dir / "manifest.json").get("preflight") or []
            if isinstance(entry, dict) and entry.get("name") == "bom_lcsc_values"
        ),
        None,
    )
    if part_check is None:
        return CheckOutcome(
            name="bom",
            status=NOT_RUN,
            detail="The bundle manifest records no bom_lcsc_values preflight result.",
            blockers=[
                "LCSC part/package check did not run; refusing to call procurement "
                "identities verified"
            ],
        )
    part_status = str(part_check.get("status", "")).upper()
    part_message = str(part_check.get("message", "")).strip()
    part_details = str(part_check.get("details", "") or "").strip()
    if part_status == "FAIL":
        # A strict-preflight header row whose pin count is not verifiable
        # (issue #7446) is not known to mismatch: don't say it does.
        problem = (
            "Assigned pin header/socket part states no verifiable pin count"
            if "pin count not verifiable" in part_message
            else "Assigned LCSC part does not match the BOM row's value/package"
        )
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=f"LCSC part check FAIL: {part_message}",
            blockers=[f"{problem}: {part_details or part_message}"],
        )
    # Stock (issue #8121, #8807): re-judge the recorded per-part observations at
    # the effective order size / inventory coverage with the same evaluator the
    # export used, so generate and verify word a shortfall identically.
    stock_check = _recorded_stock_check(options)
    stock_result, stock_record, stock_refusal = _stock_evaluation(options, stock_check)
    if stock_refusal is not None:
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=f"LCSC stock check cannot honour --quantity/--inventory-covered: {stock_refusal}",
            blockers=[stock_refusal],
        )
    stock_status = ""
    if stock_result is not None:
        stock_status = stock_result.status
        stock_message, stock_details = stock_result.message, stock_result.details
    elif stock_check is not None:
        stock_status = str(stock_check.get("status", "")).upper()
        stock_message = str(stock_check.get("message", "")).strip()
        stock_details = str(stock_check.get("details", "") or "").strip()
    if stock_status == "FAIL":
        return CheckOutcome(
            name="bom",
            status=FAILED,
            detail=f"LCSC stock check FAIL: {stock_message}",
            blockers=[
                f"Assigned LCSC part lacks stock for the order: {stock_details or stock_message}"
            ],
        )
    if part_status not in ("OK", "WARN"):
        return CheckOutcome(
            name="bom",
            status=NOT_RUN,
            detail=f"LCSC part check reported unexpected status {part_status or '(none)'}.",
            blockers=[
                "LCSC part/package check did not run; refusing to call procurement "
                "identities verified"
            ],
        )

    tht_note = (
        f"SMT CPL excludes {len(tht_refs)} manual through-hole component(s)."
        if tht_refs
        else f"CPL includes {len(tht_assembled)} through-hole component(s) for fab assembly."
        if tht_assembled
        else "every placed part is SMT."
    )
    # Keep the WARN's refs and reasons (e.g. ``J1 -> C999999 (pin count not
    # stated by part)``, issue #7446), not just its summary message.
    # Declared spec exemptions (issue #8261) are accepted but must be visible.
    warn_details = (
        f" [{part_details}]"
        if part_details
        and (
            part_status == "WARN"
            or any(
                m in part_details
                for m in ("exempt (declared)", "stale exemption", "exempt ref carries")
            )
        )
        else ""
    )
    stock_note = (
        f" Stock check {stock_status}: {stock_message}"
        + (f" [{stock_details}]" if stock_details else "")
        + "."
        if stock_record is not None and stock_record.get("inventory_covered")
        else ""
    )
    return CheckOutcome(
        name="bom",
        status=PASSED,
        detail=(
            f"{len(rows)} BOM line(s) carry procurement identifiers; part check "
            f"{part_status}: {part_message}{warn_details}; {tht_note}{stock_note}"
            + (
                f" {len(exempt_seen)} declared exempt (spec {options.bom_spec_file}): "
                + "; ".join(
                    f"{ref} ({cat}: {why})" for ref, (cat, why) in sorted(exempt_seen.items())
                )
                + "."
                if exempt_seen
                else ""
            )
        ),
    )


def _build_archive(options: ReadinessOptions) -> Path | None:
    return write_manufacturing_archive(options.output_dir)


def write_manufacturing_archive(output_dir: Path) -> Path:
    """Zip the whole manufacturing directory outside it, without a checksum cycle."""
    archive = output_dir.parent / _ARCHIVE_NAME
    if archive.exists():
        archive.unlink()
    # Deterministic bytes (Issue #6076): sorted members, fixed timestamp and
    # permissions, so identical bundle contents always yield an identical archive.
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in _bundle_files(output_dir):
            name = (Path(output_dir.name) / path.relative_to(output_dir)).as_posix()
            info = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())
    return archive


# ---------------------------------------------------------------------------
# Report composition
# ---------------------------------------------------------------------------


def _rel(options: ReadinessOptions, path: Path) -> str:
    """Input-base-relative POSIX path, as the readiness ``inputs`` contract requires.

    The base is the board directory for board-local runs and the declaring
    project for a project-declared output root (Issue #10106).
    """
    base = _input_base(options).resolve()
    return path.resolve().relative_to(base).as_posix()


def _declared_render_prefixes(options: ReadinessOptions) -> list[tuple[str, ...]]:
    """Input-base-relative ``renders`` directories of a project-declared output root.

    A declared ``[readiness] output_root`` may carry any name (Issue #10106), so
    the render exclusion cannot rely on the literal ``output`` segment alone
    (Issue #10163).  Returns the ``<output_root>/renders``,
    ``<output_root>/manufacturing/renders`` and ``<output_dir>/renders`` prefixes;
    empty for a board-local run.
    """
    if options.output_root is None:
        return []
    base = _input_base(options).resolve()
    prefixes: list[tuple[str, ...]] = []
    for directory, tail in (
        (options.output_root, ("renders",)),
        (options.output_root, ("manufacturing", "renders")),
        (options.output_dir, ("renders",)),
    ):
        resolved = directory.resolve()
        if resolved.is_relative_to(base):
            prefix = (*resolved.relative_to(base).parts, *tail)
            if prefix not in prefixes:
                prefixes.append(prefix)
    return prefixes


def _is_render_artifact(rel: Path, options: ReadinessOptions | None = None) -> bool:
    """True for ``kct render`` output under ``output/`` or ``output/manufacturing/``.

    Renders are derived presentation artifacts: the verdict depends on the PCB,
    rules and DRC/ERC reports, and a picture of the board proves nothing the PCB
    hash does not.  ``scripts/deploy-site.sh`` re-renders them, so fingerprinting
    them made every deploy invalidate committed evidence (Issue #7678).  The
    ``output/`` directory may sit at any depth: a project-declared output root
    keys receipts against the project, so board-local renders appear as
    ``<board>/output/renders/...`` (Issue #10106).

    With ``options`` carrying a project-declared output root, renders under
    ``<output_root>/renders``, ``<output_root>/manufacturing/renders`` and
    ``<output_dir>/renders`` are excluded whatever the root is named
    (Issue #10163).  ``rel`` is relative to the input base.
    """
    parts = rel.parts
    if any(parts[i : i + 2] == ("output", "renders") for i in range(len(parts) - 1)) or any(
        parts[i : i + 3] == ("output", "manufacturing", "renders") for i in range(len(parts) - 2)
    ):
        return True
    if options is None:
        return False
    # At least one segment must follow ``renders`` (the file itself).
    return any(
        len(parts) > len(prefix) and parts[: len(prefix)] == prefix
        for prefix in _declared_render_prefixes(options)
    )


def _hashable_inputs(options: ReadinessOptions) -> list[Path]:
    """Every file whose bytes the verdict depends on.

    ``read_readiness()`` additionally *requires* that every current
    ``output/*.kicad_pro``, ``output/*.kicad_dru``, ``output/*net_class_map.json``
    and ``output/fab_profile.json`` appear here, so evidence cannot omit the
    rule files it was computed against.
    """
    paths: set[Path] = (
        {
            p.resolve()
            for p in _project_dependencies(
                options.pcb, options.root, options.project_root is not None
            )
        }
        if options.pcb.is_file()
        else set()
    )
    for candidate in (
        options.pcb,
        options.schematic,
        options.project,
        options.net_class_map,
        _archive_current_paths_source(options),
        _archive_reinforcement_source(options),
        options.hv_voltage_map,
        # Every declared state's map is evidence (Issue #10782): the receipt's
        # ``inputs`` bind each one, so a consumer sees any state's drift.
        *(state.voltage_map for state in options.hv_states),
        options.schematic_spec,
    ):
        if candidate is not None and candidate.is_file():
            paths.add(candidate.resolve())

    # Every sheet reachable from the selected root is evidence too: a child
    # edit changes the released BOM/drawings (#10107).  The root stays
    # identifiable by its own path.
    if options.schematic is not None and options.schematic.is_file():
        # A ValueError (missing/outside sheet) is reported by the artifacts gate.
        with contextlib.suppress(ValueError):
            paths.update(
                _schematic_hierarchy(
                    options.schematic, options.root, options.project_root is not None
                )
            )

    output_dir = options.board_dir / "output"
    if output_dir.is_dir():
        for path in output_dir.iterdir():
            if not path.is_file():
                continue
            if (
                path.suffix in {".kicad_pro", ".kicad_dru"}
                or path.name.endswith("net_class_map.json")
                or path.name.endswith("fab_profile.json")
            ):
                paths.add(path.resolve())

    # Issue #9006: the waivers sidecar `kct check` auto-loads for this PCB
    # changes the verdict (errors -> waived), so it is evidence input like
    # the rule files.  Same lookup order as the check loader; one outside
    # the board directory is dropped by the filter below.
    from kicad_tools.validate.rules.waivers import discover_waivers_sidecar

    sidecar = discover_waivers_sidecar(options.pcb)
    if sidecar is not None:
        paths.add(sidecar.resolve())

    for directory in (options.output_dir, options.evidence_dir):
        if directory.is_dir():
            paths.update(p.resolve() for p in directory.rglob("*") if p.is_file())

    archive = options.output_dir.parent / _ARCHIVE_NAME
    if archive.is_file():
        paths.add(archive.resolve())

    spec = options.board_dir / "project.kct"
    if spec.is_file():
        paths.add(spec.resolve())

    # Issue #9322: the CPL rotation sidecar changes the shipped CPL, so it is
    # provenance like the waivers sidecar; one outside the board directory is
    # dropped by the filter below.
    from kicad_tools.export.rotation_overrides import discover_rotation_overrides

    rotations = discover_rotation_overrides(options.pcb)
    if rotations is not None:
        paths.add(rotations.resolve())

    # Issue #10106: a project-declared output root publishes release artifacts
    # outside the board directory; hashable inputs are then bounded by (and
    # keyed against) the declaring project instead of the board directory.
    base = _input_base(options).resolve()
    return sorted(
        p
        for p in paths
        if p.is_relative_to(base)
        and p.name != _REPORT_NAME
        and not _is_transient_local(p.relative_to(base))
        and not _is_private_hold(p.relative_to(base))
        and not _is_render_artifact(p.relative_to(base), options)
    )


# Inputs whose failure to read or parse means the CPL rotation re-derivation
# cannot run (issue #9346): the retained CSVs and the board PCB.  ``ParseError``
# is the s-expression parser's (a ``ValueError``), raised by ``PCB.load`` on a
# malformed board; ``FileFormatError`` for a file that is not a PCB.  The
# sidecar has its own error type and message; anything else reaching this
# point used to hit a blanket ``except Exception`` that silently skipped the
# check, and must be reported instead.
_CPL_REDERIVATION_INPUT_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    csv.Error,
    UnicodeDecodeError,
    ParseError,
    FileFormatError,
)


def _cpl_rotation_state(options: ReadinessOptions) -> tuple[Any, str | None]:
    """Re-derive the shipped CPL's rotation provenance (issue #9322).

    Returns ``(RotationReview | None, problem)``.  Reads the shipped BOM/CPL for
    the LCSC numbers and footprint names the export actually used, so the
    recorded corrections are the ones keyed against the shipped files.  ``(None,
    None)`` means there is nothing to report (no CPL, or a board the export step
    could not have parsed); a non-``None`` problem string means the
    re-derivation could not be trusted -- an invalid sidecar, or an input or
    unexpected failure, which callers must report rather than skip silently
    (issue #9346: a check that cannot run must never look like one that passed).
    """
    if not options.assembly or not options.pcb.is_file():
        return None, None
    cpl = next(iter(sorted(options.output_dir.glob("cpl*.csv"))), None)
    if cpl is None:
        return None, None
    from kicad_tools.export.assembly import resolve_pnp_config, review_cpl_rotations
    from kicad_tools.export.pnp import PnPExportConfig
    from kicad_tools.export.rotation_overrides import RotationOverridesError
    from kicad_tools.manufacturers import get_fab_family

    # Mirror the export's effective PnP config: --include-tht exported with an
    # explicit exclude_tht=False (cli.export_cmd._build_configs), so the
    # re-derived placement set must resolve the same way instead of assuming
    # the fab default (#9346).
    pnp_config = resolve_pnp_config(
        get_fab_family(options.manufacturer),
        PnPExportConfig(exclude_tht=False) if options.include_tht else None,
    )
    try:
        names: dict[str, str] = {}
        header, rows = _read_csv_rows(cpl)
        lowered = [column.strip().lower() for column in header]
        ref_col = next(
            (lowered.index(n) for n in ("designator", "reference", "ref") if n in lowered), 0
        )
        pkg_col = next((lowered.index(n) for n in ("package", "footprint") if n in lowered), None)
        if pkg_col is not None:
            for row in rows:
                if max(ref_col, pkg_col) < len(row) and row[ref_col].strip():
                    names[row[ref_col].strip()] = row[pkg_col].strip()
        lcsc: dict[str, str] = {}
        for bom in sorted(options.output_dir.glob("bom*.csv")):
            bom_header, bom_rows = _read_csv_rows(bom)
            bom_lowered = [column.strip().lower() for column in bom_header]
            d_col = next((i for i, n in enumerate(bom_lowered) if n.startswith("designator")), None)
            l_col = next((i for i, n in enumerate(bom_lowered) if n.startswith("lcsc")), None)
            if d_col is None or l_col is None:
                continue
            for row in bom_rows:
                if max(d_col, l_col) < len(row) and row[l_col].strip():
                    for ref in re.split(r"[,;\s]+", row[d_col].strip()):
                        if ref:
                            lcsc[ref] = row[l_col].strip()
        review = review_cpl_rotations(
            options.pcb,
            options.manufacturer,
            lcsc_by_reference=lcsc,
            footprint_names=names,
            pnp_config=pnp_config,
        )
    except RotationOverridesError as exc:
        return None, f"CPL rotation sidecar is invalid: {exc}"
    except _CPL_REDERIVATION_INPUT_ERRORS as exc:
        logger.warning("CPL rotation re-derivation skipped: %s: %s", type(exc).__name__, exc)
        return None, f"CPL rotation re-derivation skipped ({type(exc).__name__}: {exc})"
    except Exception as exc:
        logger.warning(
            "CPL rotation re-derivation failed unexpectedly: %s: %s",
            type(exc).__name__,
            exc,
        )
        return None, f"CPL rotation re-derivation failed ({type(exc).__name__}: {exc})"
    return review, None


def _verify_cpl_centers(
    expected: dict[str, tuple[float, float]],
    columns: list[str],
    rows: list[list[str]],
    ref_col: int,
) -> list[str]:
    """Compare declared component centres in the retained CPL output frame."""
    if not expected:
        return []
    xy_cols = next(
        (
            (columns.index(x), columns.index(y))
            for x, y in (("mid x", "mid y"), ("posx", "posy"))
            if x in columns and y in columns
        ),
        None,
    )
    if xy_cols is None:
        return ["CPL is missing coordinates for placements with declared footprint centers"]
    retained = {row[ref_col].strip(): row for row in rows if ref_col < len(row)}
    problems = []
    for ref, xy in expected.items():
        row = retained.get(ref, [])
        try:
            matches = all(
                float(row[col].strip().removesuffix("mm")) == float(f"{value:.4f}")
                for col, value in zip(xy_cols, xy, strict=True)
            )
        except (IndexError, ValueError):
            matches = False
        if not matches:
            problems.append(
                f"CPL position for {ref} must be ({xy[0]:.4f}, {xy[1]:.4f}) mm; regenerate the bundle"
            )
    return problems


def _verify_cpl_rotations(options: ReadinessOptions) -> list[str]:
    """Compare the retained CPL with project overrides and previewed catalog offsets."""
    from kicad_tools.export.rotation_overrides import SOURCE_CATALOG, SOURCE_GLOB

    if not options.assembly:
        return []
    review, problem = _cpl_rotation_state(options)
    if problem:
        # An invalid sidecar, or a re-derivation that could not run (issue
        # #9346): report it instead of letting the check pass by omission.
        return [problem]
    if review is None:
        return []
    reviewed_parts = [entry for entry in review.applied if entry["source"] != SOURCE_GLOB]
    if not reviewed_parts and not review.cpl_centers_mm:
        return []
    cpl = next(iter(sorted(options.output_dir.glob("cpl*.csv"))), None)
    if cpl is None:
        return []
    header, rows = _read_csv_rows(cpl)
    lowered = [column.strip().lower() for column in header]
    ref_col = next(
        (lowered.index(n) for n in ("designator", "reference", "ref") if n in lowered), 0
    )
    rot_col = next((lowered.index(n) for n in ("rotation", "rot") if n in lowered), None)
    problems = _verify_cpl_centers(review.cpl_centers_mm, lowered, rows, ref_col)
    if rot_col is None:
        return problems
    retained = {
        row[ref_col].strip(): row[rot_col].strip()
        for row in rows
        if max(ref_col, rot_col) < len(row)
    }
    for entry in reviewed_parts:
        ref = entry["reference"]
        expected = f"{review.rotations[ref]:.1f}"
        if ref not in retained:
            continue
        try:
            same_angle = float(retained[ref]) == float(expected)
        except ValueError:
            same_angle = False
        if not same_angle:
            source = (
                f"JLCPCB catalog correction for {entry['key']}"
                if entry["source"] == SOURCE_CATALOG
                else Path(review.sidecar).name
            )
            problems.append(
                f"CPL rotation for {ref} is {retained[ref]} but the current "
                f"{source} gives {expected}; regenerate the bundle"
            )
    return problems


def _cpl_rotation_report_entry(options: ReadinessOptions) -> dict[str, Any] | None:
    """The ``cpl_rotations`` evidence block for ``readiness.json``, if any.

    ``None`` when there is genuinely nothing to report (no CPL, or a board the
    export step could not have parsed).  A re-derivation that could not be
    trusted (invalid sidecar, unreadable input, unexpected failure) is recorded
    as a skip so the evidence never shows a silently-skipped check as a pass
    (issue #9346).
    """
    review, problem = _cpl_rotation_state(options)
    if review is not None:
        block: dict[str, Any] = review.to_report(
            _rel(options, Path(review.sidecar)) if review.sidecar else None
        )
        return block
    if problem is not None:
        return {"rederivation_skipped": problem}
    return None


def build_report(
    options: ReadinessOptions,
    checks: Sequence[CheckOutcome],
    metrics: dict[str, Any],
    fingerprint: EngineFingerprint,
    extra_inputs: Sequence[Path] = (),
) -> dict[str, Any]:
    """Compose the readiness-v1 document from the gate outcomes."""
    blockers: list[str] = []
    for check in checks:
        blockers.extend(check.blockers)

    if any(check.status == FAILED for check in checks):
        status = STATUS_BLOCKED
    elif any(check.status == NOT_RUN for check in checks):
        status = STATUS_UNVERIFIED
    else:
        status = STATUS_READY

    # Defence in depth: `ready` is only ever reachable with every required
    # check named AND passed AND no blockers.  There is no bypass flag.
    named = {check.name for check in checks if check.status == PASSED}
    if status == STATUS_READY and (blockers or not set(REQUIRED_CHECKS).issubset(named)):
        status = STATUS_BLOCKED
        missing = sorted(set(REQUIRED_CHECKS) - named)
        if missing:
            blockers.append(f"Required checks did not pass: {', '.join(missing)}.")

    # Issue #7261: an open known defect means the board fails its own spec,
    # whatever the automated checks say.  Exceptions/advisories keep ready.
    known_defects = defects(options.known_issues)
    if known_defects:
        status = STATUS_BLOCKED
        blockers.extend(
            f"known defect #{entry['issue']}: {entry['summary']}" for entry in known_defects
        )

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "checked_at": options.checked_at or _iso_now(),
        "mode": options.mode,
        "status": status,
        "blockers": blockers,
        "checks": [check.to_dict() for check in checks],
        "engine": fingerprint.to_dict(),
        "manufacturer": options.manufacturer,
    }
    if options.known_issues:
        report["known_issues"] = [dict(entry) for entry in options.known_issues]

    # Issue #8643: a stock-default .kicad_pro means DRC ran on KiCad defaults.
    # Recorded as a warning only; the missing-project refusal is in resolve_options.
    from kicad_tools.sidecars import project_rules_findings

    default_rules = [
        f for f in project_rules_findings(options.pcb) if f["code"] == "project_default"
    ]
    if default_rules:
        report["warnings"] = default_rules

    evidence = {check.name: check.evidence for check in checks if check.evidence}
    if evidence:
        report["evidence"] = evidence
    if metrics and status != STATUS_UNVERIFIED:
        report["metrics"] = metrics

    root = _input_base(options).resolve()
    hashed = set(_hashable_inputs(options))
    for path in extra_inputs:
        resolved = Path(path).resolve()
        if not resolved.is_file() or not resolved.is_relative_to(root):
            raise ValueError(f"extra readiness input is not a board file: {path}")
        if not _is_render_artifact(resolved.relative_to(root), options):
            hashed.add(resolved)
    report["inputs"] = {
        _rel(options, path): readiness_input_hash(_rel(options, path), path.read_bytes())
        for path in sorted(hashed)
    }
    if options.net_class_map is not None and not options.net_class_map_implicit:
        # Board refresh must preserve the explicit selection across staging.
        report["selected_net_class_map"] = os.path.relpath(options.net_class_map, options.board_dir)
    # Issue #7277: record which source bytes each report readiness itself
    # produced was computed from, so report binding can tell "produced for
    # this PCB" from merely "pinned beside it".
    if options.pcb.is_file():
        report["source_pcb"] = _rel(options, options.pcb)
        pcb_sha = _sha256_file(options.pcb)
        produced = {
            _rel(options, path): pcb_sha
            for path in (
                options.evidence_dir / "native-drc.json",
                options.evidence_dir / "native-drc-raw.json",
            )
            if path.is_file()
        }
        if produced:
            report["report_sources"] = produced
    cpl_block = _cpl_rotation_report_entry(options)
    if cpl_block is not None:
        report["cpl_rotations"] = cpl_block
    if options.output_root is not None:
        # Declared layout (Issue #10106): board sources, sibling dependencies
        # and the released artifacts share one portable input base (the
        # declaring project) and the receipt names both that base and the
        # declared output root explicitly, so a moved project still verifies.
        report["project_root"] = Path(os.path.relpath(root, options.board_dir.resolve())).as_posix()
        report["output_root"] = options.output_root.resolve().relative_to(root).as_posix()
        if options.schematic is not None and options.schematic.is_file():
            report["schematic_selection"] = "implicit" if options.schematic_implicit else "explicit"
            report["schematic_root"] = options.schematic.resolve().relative_to(root).as_posix()
    else:
        external = _external_dependencies(options)
        if external:
            # Hash the exact collected out-of-directory dependencies (Issue #5813).
            report["project_root"] = os.path.relpath(options.root, options.board_dir.resolve())
            report["external_inputs"] = {
                p.relative_to(options.root).as_posix(): _sha256_file(p) for p in external
            }
    return report


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _snapshot_inventory(root: Path, held_dirs: set[Path] | None = None) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _sha256_file(path)
        for path in sorted(root.rglob("*"))
        if (not held_dirs or path.parent not in held_dirs)
        and path.is_file()
        and not any(
            part in {".git", ".venv", "readiness-verification", "readiness-attempt"}
            for part in path.relative_to(root).parts
        )
        and not _is_private_hold(path.relative_to(root))
    }


def _release_changes(
    board_dir: Path, before: dict[str, str], external_before: dict[Path, str]
) -> list[str]:
    """Name changed inputs relative to the original board directory."""
    return _inventory_changes(before, _snapshot_inventory(board_dir)) + _external_input_changes(
        board_dir, external_before
    )


def _external_input_changes(board_dir: Path, external_before: dict[Path, str]) -> list[str]:
    changes = []
    for path, digest in sorted(external_before.items()):
        if not path.is_file():
            kind = "removed"
        elif _sha256_file(path) != digest:
            kind = "modified"
        else:
            continue
        relative = Path(os.path.relpath(path, board_dir)).as_posix()
        changes.append(f"{kind} external input {relative}")
    return changes


def _publish_candidate(
    candidate: Path,
    destination: Path,
    before: dict[str, str],
    *,
    sibling_release: tuple[Path, Path, dict[str, str]] | None = None,
    receipt: Path | None = None,
    external_before: dict[Path, str] | None = None,
) -> None:
    """Hold every publisher lock and backup until the whole checked release is installed."""
    regions = [PublicationRegion(candidate, destination, before)]
    if sibling_release is not None:
        regions.append(PublicationRegion(*sibling_release))
    publish_regions(
        regions,
        _snapshot_inventory,
        publish_last=receipt,
        external_changes=partial(_external_input_changes, destination, external_before)
        if external_before
        else None,
    )


def _remove_fill_local_settings(evidence: Path) -> None:
    """Discard per-user files written beside a snapshot by refill or subsequent DRC."""
    for name in ("fill-saved", "fill-refilled"):
        directory = evidence / name
        for path in sorted(directory.rglob("*"), reverse=True):
            if _is_transient_local(path.relative_to(directory)):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)


def _retain_other_diagnostics(previous: Path, staged: Path) -> None:
    """Keep operator files alongside newly generated diagnostics in shared subdirectories."""
    for entry in previous.iterdir():
        target = staged / entry.name
        if target.is_symlink():
            continue
        if entry.is_dir() and not entry.is_symlink():
            if not target.exists():
                shutil.copytree(entry, target, symlinks=True)
            elif target.is_dir():
                _retain_other_diagnostics(entry, target)
        elif not target.exists():
            shutil.copy2(entry, target, follow_symlinks=False)


def _publish_diagnostics(source: Path | None, destination: Path, report: dict) -> Path:
    """Publish this run's receipts and complete fill snapshots together."""
    destination.mkdir(parents=True, exist_ok=True)
    snapshots = {"fill-saved", "fill-refilled"}
    with (
        _publication_lock(destination / ".readiness-publish.lock"),
        tempfile.TemporaryDirectory(dir=destination) as temp,
    ):
        incoming = Path(temp) / "incoming"
        backup = Path(temp) / "backup"
        incoming.mkdir()
        backup.mkdir()
        if source is not None and source.is_dir():
            shutil.copytree(source, incoming, dirs_exist_ok=True)
            for entry in incoming.iterdir():
                prior = destination / entry.name
                if (
                    entry.name not in snapshots
                    and entry.is_dir()
                    and prior.is_dir()
                    and not prior.is_symlink()
                ):
                    _retain_other_diagnostics(prior, entry)
        (incoming / "readiness.json").write_text(json.dumps(report, indent=2) + "\n")

        # Withdraw the old receipts first and install the new ones last. A
        # missing snapshot or fill receipt removes its previous incarnation.
        receipts = ["readiness.json", "fill-consistency.json"]
        names = snapshots | {entry.name for entry in incoming.iterdir()}
        order = receipts + sorted(names.difference(receipts))
        with ExitStack() as rollback:
            for name in order:
                prior = destination / name
                if prior.exists() or prior.is_symlink():
                    os.replace(prior, backup / name)
                    rollback.callback(os.replace, backup / name, prior)
            for name in reversed(order):
                new = incoming / name
                if new.exists():
                    os.replace(new, destination / name)
                    rollback.callback(os.replace, destination / name, new)
            rollback.pop_all()
    return destination / "readiness.json"


def _preflight_failure(
    options: ReadinessOptions, original: Path, exc: Exception
) -> ReadinessResult:
    """Report an unresolvable dependency without touching sources or any release."""
    name = "readiness-verification" if options.operation == "verify" else "readiness-attempt"
    diagnostics = _diagnostics_dir(options, original, name)
    report = {
        "schema_version": 1,
        "status": STATUS_BLOCKED,
        "mode": options.mode,
        "blockers": [f"Readiness candidate was not published: {exc}"],
        "checks": [],
    }
    report_path = _publish_diagnostics(None, diagnostics, report)
    return ReadinessResult(report, report_path, 1)


def _diagnostics_dir(options: ReadinessOptions, original: Path, name: str) -> Path:
    """Where a run's diagnostics (verification / attempt receipts) belong.

    Board-local runs keep them under ``<board>/output/``; a project-declared
    output root keeps them under the declared root (Issue #10106), even when
    that root sits inside the board directory.
    """
    if options.output_root is not None:
        return options.output_root / name
    return original / "output" / name


def run_readiness(options: ReadinessOptions, engines: Engines | None = None) -> ReadinessResult:
    """Inspect an isolated candidate; publish generation only after all gates pass.

    Verification writes diagnostics outside the shipped package and preserves its
    PCB, native context, instructions, manifest, nested ZIP and outer archive.
    """
    engines = engines or Engines()
    if options.checked_at is None:
        options = replace(options, checked_at=_iso_now())
    original = options.board_dir.resolve()
    source_root = options.root
    project_base = options.project_base
    # Issue #10106: a project-declared output root publishes the release under
    # a dedicated root.  When that root sits inside the board directory the
    # copy of the board already carries it and the single board-region publish
    # covers it; when it is a sibling, it is staged and published as its own
    # region under the same publication transaction as the editable board.
    declared_root = options.output_root.resolve() if options.output_root is not None else None
    release_region = (
        declared_root
        if declared_root is not None and not declared_root.is_relative_to(original)
        else None
    )
    spec_file: Path | None = None
    options = replace(options, bom_spec_searched=original)
    try:
        from kicad_tools.export.bom_spec_overlay import find_spec_file

        spec_file = find_spec_file(options.pcb.parent)
    except Exception as exc:  # reported by the bom gate, never silent (#8727)
        options = replace(options, bom_spec_error=f"spec lookup failed: {exc}")
    if spec_file is not None:
        options = replace(options, bom_spec_file=spec_file.resolve())
    try:
        externals = _external_dependencies(options)
    except (OSError, ValueError) as exc:
        return _preflight_failure(options, original, exc)
    external_before = {p: _sha256_file(p) for p in externals}
    if spec_file is not None and not spec_file.resolve().is_relative_to(original):
        external_before[spec_file.resolve()] = _sha256_file(spec_file.resolve())
    before = _snapshot_inventory(original)
    release_before = (
        _snapshot_inventory(release_region)
        if release_region is not None and release_region.is_dir()
        else {}
    )
    release_prefix = (
        release_region.relative_to(project_base).as_posix() if release_region is not None else None
    )
    diagnostic_name = (
        "readiness-verification" if options.operation == "verify" else "readiness-attempt"
    )
    diagnostics = _diagnostics_dir(options, original, diagnostic_name)
    with tempfile.TemporaryDirectory(prefix="kct-readiness-candidate-") as temporary:
        # Use the same physical path as project_base when TMPDIR names a symlink.
        temporary_root = Path(temporary).resolve()
        candidate_root = temporary_root / "board"
        candidate = candidate_root / original.relative_to(project_base)
        candidate_source_root = candidate_root / source_root.relative_to(project_base)
        shutil.copytree(
            original,
            candidate,
            ignore=shutil.ignore_patterns(
                ".git",
                ".venv",
                "readiness-verification",
                "readiness-attempt",
                f"{PUBLICATION_HOLD_PREFIX}*",
            ),
        )
        candidate_release: Path | None = None
        if release_region is not None:
            candidate_release = candidate_root / release_region.relative_to(project_base)
            if release_region.is_dir():
                shutil.copytree(
                    release_region,
                    candidate_release,
                    ignore=shutil.ignore_patterns(
                        ".git",
                        ".venv",
                        "readiness-verification",
                        "readiness-attempt",
                        f"{PUBLICATION_HOLD_PREFIX}*",
                    ),
                )

        for source in externals:
            target = candidate_source_root / source.relative_to(source_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

        # A spec above ``board_dir`` is not in the copied tree.  Mirror it so the
        # exporter's own spec lookup (bom_lcsc_values preflight, overlay) sees the
        # same spec the bom gate uses (#8727).  Outside the project root it goes in the
        # temp directory: an ancestor of the candidate, but not part of it (the
        # candidate root IS the candidate when no project root is given).
        if options.bom_spec_file is not None and not options.bom_spec_file.is_relative_to(original):
            spec = options.bom_spec_file
            spec_target = (
                candidate_source_root / spec.relative_to(source_root)
                if spec.is_relative_to(source_root)
                else temporary_root / spec.name
            )
            spec_target.parent.mkdir(parents=True, exist_ok=True)
            if not spec_target.exists():
                shutil.copy2(spec, spec_target)

        def remap(path: Path | None) -> Path | None:
            if path is None:
                return None
            return candidate_source_root / path.resolve().relative_to(source_root)

        def remap_required(path: Path) -> Path:
            remapped = remap(path)
            assert remapped is not None  # only a None input maps to None
            return remapped

        diagnostic_source = None
        try:
            if options.output_root is not None:
                staged_evidence = (
                    candidate_root / options.output_root.resolve().relative_to(project_base)
                ) / ("readiness" if options.operation == "generate" else diagnostic_name)
            else:
                staged_evidence = (
                    candidate
                    / "output"
                    / ("readiness" if options.operation == "generate" else diagnostic_name)
                )
            staged = replace(
                options,
                check_args=_map_explicit_current_paths(options.check_args, remap_required),
                board_dir=candidate,
                project_root=candidate_source_root,
                declared_project_root=candidate_root if options.declared_project_root else None,
                pcb=candidate / options.pcb.resolve().relative_to(original),
                schematic=remap(options.schematic),
                schematic_spec=remap(options.schematic_spec),
                project=remap(options.project),
                output_dir=candidate_root / options.output_dir.resolve().relative_to(project_base),
                output_root=remap(options.output_root),
                net_class_map=remap(options.net_class_map),
                hv_voltage_map=remap(options.hv_voltage_map),
                hv_states=tuple(
                    replace(state, voltage_map=remap_required(state.voltage_map))
                    for state in options.hv_states
                ),
                evidence_dir=staged_evidence,
            )
            copied = _snapshot_inventory(candidate)
            if copied != before:
                raise RuntimeError(
                    _with_changes(
                        "Source changed while creating candidate snapshot",
                        _inventory_changes(before, copied),
                    )
                )
            if (
                candidate_release is not None
                and release_region is not None
                and release_region.is_dir()
            ):
                copied_release = _snapshot_inventory(candidate_release)
                if copied_release != release_before:
                    raise RuntimeError(
                        _with_changes(
                            "Release changed while creating candidate snapshot",
                            _inventory_changes(release_before, copied_release),
                        )
                    )
            if engines is not None and engines.package_extras is not None:
                staged.source_pcb_bytes = staged.pcb.read_bytes()
            if options.operation == "generate" and options.output_dir.exists():
                manifest = _read_json(options.output_dir / "manifest.json")
                if manifest.get("producer") != "kct readiness":
                    raise ValueError(
                        "Existing package is not a generic readiness package; use --verify and regenerate it with its recipe"
                    )
                shutil.rmtree(staged.output_dir)
            diagnostic_source = staged.evidence_dir
            # Generation can start with evidence copied from a previous release.
            # A failure before the fill gate must not publish that older context.
            if options.operation == "generate":
                for name in ("fill-saved", "fill-refilled", "fill-consistency.json"):
                    prior = diagnostic_source / name
                    if prior.exists():
                        prior.rename(Path(temporary) / name)
            try:
                result = _run_readiness_candidate(staged, engines)
            finally:
                _remove_fill_local_settings(diagnostic_source)
            changes = _release_changes(original, before, external_before)
            if release_region is not None and release_region.is_dir():
                # Concurrent edits to the published artifacts under the declared
                # output root refuse publication, exactly like board-local ones.
                for change in _inventory_changes(
                    release_before, _snapshot_inventory(release_region)
                ):
                    kind, _, name = change.partition(" ")
                    changes.append(f"{kind} {release_prefix}/{name}")
            if changes:
                raise RuntimeError(
                    "Release changed while checks were running: " + ", ".join(changes)
                )
            if options.operation == "generate" and result.exit_code == 0:
                sibling_release = None
                if release_region is not None and candidate_release is not None:
                    sibling_release = (candidate_release, release_region, release_before)
                    report_root = release_region / result.report_path.relative_to(candidate_release)
                else:
                    report_root = original / result.report_path.relative_to(candidate)
                _publish_candidate(
                    candidate,
                    original,
                    before,
                    sibling_release=sibling_release,
                    receipt=report_root,
                    external_before=external_before,
                )
                return replace(result, report_path=report_root)
            report = result.report
            if options.operation == "generate":
                report["candidate_not_published"] = True
        except (KiCadEnvironmentError, EvidenceEnvironmentError):
            # Issue #6962 / #10646: the environment, not the board, failed --
            # write no evidence at all, not even a blocked diagnostic receipt.
            raise
        except Exception as exc:
            report = {
                "schema_version": 1,
                "status": STATUS_BLOCKED,
                "mode": options.mode,
                "blockers": [f"Readiness candidate was not published: {exc}"],
                "checks": [],
            }
            if options.operation == "generate":
                report["candidate_not_published"] = True
            result = ReadinessResult(report, diagnostics / "readiness.json", 1)
        report_path = _publish_diagnostics(diagnostic_source, diagnostics, report)
        return replace(result, report_path=report_path)


def _run_readiness_candidate(
    options: ReadinessOptions, engines: Engines | None = None
) -> ReadinessResult:
    """Run every applicable gate on an isolated candidate and emit the report.

    The ordering is not cosmetic:

    1. Refill the pours and **save the canonical PCB** — so the checkers and
       the export all read the same copper (the issue's saved-vs-refilled
       divergence defect).
    2. ``kct check`` at the resolved tier (writes the machine-readable report
       the warning review reuses; no second check run).
    3. The mandatory independent native DRC cross-gate, on the saved board.
    4. LVS evidence, warning review, HV isolation.
    5. Export + drawings + README + full-bundle manifest + provenance, from
       that same saved board.
    6. BOM / CPL procurement identity.
    7. Package the archive outside the checksummed directory, then hash
       everything into the report.
    """
    engines = engines or Engines()
    options.evidence_dir.mkdir(parents=True, exist_ok=True)

    checks: list[CheckOutcome] = []
    metrics: dict[str, Any] = {}

    # Issue #9747: keep the staged board from either side of the cleanup
    # steps so Gate 1 can attribute candidate-only findings to copper_cleanup
    # instead of pointing at the committed board.  Outside ``board_dir`` (and
    # ``output/``), so they are never published or bundled; the candidate
    # temp tree is deleted with them.
    pre_cleanup = post_cleanup = None
    if options.operation == "generate" and not options.skip_cleanup:
        pre_cleanup = options.board_dir.parent / f".kct-pre-cleanup-{options.pcb.name}"
        post_cleanup = options.board_dir.parent / f".kct-post-cleanup-{options.pcb.name}"
        pre_cleanup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(options.pcb, pre_cleanup)
    cleanup = _copper_cleanup(options)
    options = replace(options, cleanup_record=cleanup)
    metrics["copper_cleanup"] = cleanup
    if post_cleanup is not None:
        shutil.copy2(options.pcb, post_cleanup)

    prep = _assembly_prep(options)
    options = replace(options, assembly_prep_record=prep)
    metrics["assembly_prep"] = prep
    if options.operation == "generate":
        metrics["lcsc_merge_source"] = (
            str(options.merge_lcsc_from) if options.merge_lcsc_from else "none"
        )

    if options.operation == "generate":
        preparation = engines.refill(options.pcb)
        if not preparation.ok or preparation.returncode != 0:
            checks.append(
                CheckOutcome(
                    "generation", NOT_RUN, preparation.detail, blockers=["Candidate refill failed."]
                )
            )

    fill_evidence: dict[str, Any] = {}
    fill = _gate_refill(options, engines, evidence=fill_evidence)
    checks.append(fill)

    # Issue #9799 (#9795 phase 3): the default silk legalisation pass runs on
    # the staged candidate after the pour refill and BEFORE Gate 1 -- the
    # first check that judges silk -- so the checks, plots and hashed bundle
    # below all consume these same repaired bytes.  A repair first attempted
    # after a failed pre-gate would be too late for the tapeout flow that
    # delegates here.  Verify never mutates the board.
    metrics["silk_fix"] = None
    if options.operation == "generate" and options.silk_fix:
        from .silk_default_pass import run_default_silk_pass

        silk_fix = run_default_silk_pass(options.pcb, mfr=options.manufacturer, quiet=True)
        if silk_fix and silk_fix.get("board"):
            silk_fix["board"] = _rel(options, options.pcb)
        metrics["silk_fix"] = silk_fix

    checked_sources = {
        path: _sha256_file(path)
        for path in [
            options.pcb,
            *_project_dependencies(options.pcb, options.root, options.project_root is not None),
        ]
    }
    kct_check, check_report = _gate_kct_check(
        options, engines, pre_cleanup=pre_cleanup, post_cleanup=post_cleanup
    )
    checks.append(kct_check)

    native, native_report = _gate_native_drc(options, engines)
    checks.append(native)
    refilled_path = fill_evidence.get("refilled_pcb")
    if refilled_path and (refilled_pcb := options.board_dir / refilled_path).is_file():
        refilled_check, _ = _gate_native_drc(
            replace(
                options, pcb=refilled_pcb, evidence_dir=options.evidence_dir / "refilled-native"
            ),
            engines,
        )
        refilled_check.name = "native_refilled_drc"
        checks.append(refilled_check)

    dru_loaded = _gate_dru_loaded(options, native_report)
    if dru_loaded is not None:
        checks.append(dru_loaded)

    lvs, lvs_metrics = _gate_lvs(check_report)
    checks.append(lvs)
    metrics.update(lvs_metrics)

    warning_review, warning_counts = _gate_warning_review(options, check_report, engines)
    checks.append(warning_review)

    hv = _gate_hv_isolation(options)
    if hv is not None:
        checks.append(hv)

    try:
        tht_refs = sorted(engines.through_hole_refs(options.pcb))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("could not determine through-hole parts: %s", exc)
        tht_refs = []

    # Only a fab whose CPL auto-excludes THT has a hand-solder set; elsewhere
    # (JLCPCB, issue #7239) THT parts are placed by the fab and listed as such.
    if _fab_excludes_tht(options.manufacturer):
        tht_assembled: list[str] = []
    else:
        tht_assembled, tht_refs = tht_refs, []
    checks.append(_gate_artifacts(options, engines, warning_counts, tht_refs, tht_assembled))
    checks.append(_gate_bom(options, engines, tht_refs, tht_assembled))
    if options.assembly:
        _, stock_record, _ = _stock_evaluation(options, _recorded_stock_check(options))
        # Issue #10646: a stock check the offline catalog never had a say in
        # describes the host that ran the export, not the board.  Refusing
        # here keeps the staged candidate from ever being published.
        _require_recorded_catalog(options, stock_record)
        if stock_record is not None:
            metrics["lcsc_stock_order"] = stock_record
    if engines.extra_checks is not None:
        try:
            checks.extend(engines.extra_checks(options))
        except Exception as exc:
            checks.append(
                CheckOutcome(
                    "board_checks",
                    NOT_RUN,
                    f"board-specific checks could not run: {exc}",
                    blockers=[f"Board-specific checks could not run ({exc})."],
                )
            )
    if any(
        not path.is_file() or _sha256_file(path) != digest
        for path, digest in checked_sources.items()
    ):
        checks.append(
            CheckOutcome(
                "candidate_identity",
                FAILED,
                "A checked source changed during checking/export.",
                blockers=["Checked PCB or native dependencies changed before publication."],
            )
        )

    if options.archive and options.operation == "generate":
        _build_archive(options)

    summary = (
        check_report.get("summary", {}) if isinstance(check_report.get("summary"), dict) else {}
    )
    drc_counts = [int(summary.get("errors", 0) or 0)]
    if native_report.get("ran"):
        drc_counts.append(int(native_report.get("error_count") or 0))
    # Max, never sum: the two engines detect overlapping populations.
    metrics["drc_violations"] = max(drc_counts)
    try:
        metrics.update(engines.net_metrics(options.pcb))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("could not compute routing metrics: %s", exc)

    rule_files = [p for p in (options.project, options.net_class_map) if p is not None]
    rule_files.extend(sorted((options.board_dir / "output").glob("*.kicad_dru")))
    fingerprint = build_fingerprint(
        options.manufacturer,
        rule_files,
        kicad_cli_version=engines.kicad_cli_version(),
        recipe=options.recipe,
    )

    _write_known_issues_evidence(options)
    extra_inputs = list(engines.extra_inputs(options)) if engines.extra_inputs else []
    report = build_report(options, checks, metrics, fingerprint, extra_inputs=extra_inputs)
    report_path = _report_path(options)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n")

    # Round-trip through the consumer-side validator: a report this runner
    # calls `ready` must be one the gallery accepts, or it is not ready.
    # A project-declared output root passes its trusted layout along so the
    # receipt is read from (and its inputs resolved against) the declared
    # locations instead of the fixed board-local ones (Issue #10106).
    validated = read_readiness(options.board_dir, layout=readiness_layout(options))
    if report["status"] == STATUS_READY and validated.get("status") != STATUS_READY:
        report["status"] = STATUS_BLOCKED
        report["blockers"] = [
            *report["blockers"],
            *validated.get("blockers", ["Readiness evidence failed validation."]),
        ]
        report_path.write_text(json.dumps(report, indent=2) + "\n")

    exit_code = 0 if report["status"] == STATUS_READY else 1
    return ReadinessResult(
        report=report,
        report_path=report_path,
        exit_code=exit_code,
        baseline_record=options.baseline_record,
    )


def _write_known_issues_evidence(options: ReadinessOptions) -> None:
    """Bind ``known_issues`` into the hashed evidence (Issue #7261).

    ``readiness.json`` is not itself hashed, so the list is also written to
    ``<evidence>/known-issues.json``, which ``inputs`` hashes and
    ``read_readiness()`` compares against the report.  No entries, no file.
    """
    path = options.evidence_dir / KNOWN_ISSUES_FILENAME
    if options.known_issues:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"known_issues": [dict(entry) for entry in options.known_issues]}
        path.write_text(json.dumps(payload, indent=2) + "\n")
    elif path.exists():
        path.unlink()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_report(result: ReadinessResult, options: ReadinessOptions) -> None:
    report = result.report
    print(f"Readiness: {report['status'].upper()}  ({options.mode}, {options.manufacturer})")
    print(f"  Board  : {options.pcb}")
    print(f"  Report : {result.report_path}")
    print()
    for check in report["checks"]:
        print(f"  [{check['status']:>8s}] {check['name']}: {check['detail']}")
    base = result.baseline_record or options.baseline_record
    if base is not None:
        print()
        print(f"  Warnings introduced since baseline {base['baseline']}:")
        for rule, n in base["introduced"].items():
            print(
                f"    {rule}: +{n} ({base['previous_counts'].get(rule, 0)} -> "
                f"{base['current_counts'].get(rule, 0)})"
            )
        if not base["introduced"]:
            print("    none")
    if report.get("known_issues"):
        print()
        print(f"  {len(report['known_issues'])} known issue(s):")
        for entry in report["known_issues"]:
            print(f"    - #{entry['issue']} [{entry['kind']}] {entry['summary']}")
    if report["blockers"]:
        print()
        print(f"  {len(report['blockers'])} blocker(s):")
        for blocker in report["blockers"]:
            print(f"    - {blocker}")


def build_parser() -> argparse.ArgumentParser:
    """Standalone parser for ``python -m kicad_tools.cli.readiness_cmd``."""
    parser = argparse.ArgumentParser(
        prog="kct readiness",
        description=(
            "Run the manufacturing-readiness / tapeout gates and emit hash-bound "
            "output/readiness.json evidence."
        ),
    )
    add_readiness_arguments(parser)
    return parser


def add_readiness_arguments(parser: argparse.ArgumentParser) -> None:
    """Declare the readiness arguments on *parser* (shared with the unified CLI)."""
    parser.add_argument(
        "board",
        help="Board directory or routed .kicad_pcb to sign off",
    )
    parser.add_argument(
        "--mfr",
        "-m",
        dest="manufacturer",
        default=None,
        help="Fabrication tier (default: discovered from the board's recipe/manifest)",
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--verify",
        action="store_true",
        help="Verify a finished package without changing shipped files (default).",
    )
    operation.add_argument(
        "--generate",
        action="store_true",
        help="Generate a generic package transactionally; refuses recipe-finalised packages.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--assembly",
        action="store_true",
        help="Full assembly package: gerbers + drill + BOM/CPL with procurement identities (default)",
    )
    mode.add_argument(
        "--pcb-only",
        action="store_true",
        help="Bare-board package: gerbers + drill only; makes no assembly claim",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Manufacturing bundle directory (default: <pcb-dir>/manufacturing/, or "
            "<declared-output-root>/manufacturing/ when the project TOML declares "
            "[readiness] output_root); must be named 'manufacturing' and stay inside "
            "the board directory, or inside the declared output root"
        ),
    )
    parser.add_argument(
        "--sch",
        dest="schematic",
        default=None,
        help="Path to the .kicad_sch (auto-detected by default)",
    )
    parser.add_argument(
        "--project-root",
        dest="project_root",
        default=None,
        help=(
            "Directory containing the board directory and every project dependency "
            "(schematic hierarchy, sibling symbol/footprint libraries). With a declared "
            "output root, dependencies must also be inside the declaring project. "
            "Receipt paths are relative to that declaration."
        ),
    )
    parser.add_argument(
        "--net-class-map",
        default=None,
        help="Net-class map sidecar (auto-discovered by default)",
    )
    parser.add_argument(
        "--ack-warnings",
        default="",
        help=(
            "Comma-separated rule_ids whose assembly-affecting warnings are "
            "explicitly accepted; each becomes an accepted-risk line in README.txt"
        ),
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="PATH",
        help=(
            "Previous revision (.kicad_pcb, board directory or bundle) to diff against "
            "(Issue #8664). Warnings introduced since then are listed per rule; "
            "introduced assembly-affecting warnings block unless acknowledged with "
            "--ack-warnings. Same comparison as `kct check --diff OLD NEW`."
        ),
    )
    parser.add_argument(
        "--ack-trace-quality",
        dest="ack_trace_quality",
        action="append",
        default=[],
        metavar="RULE=REASON",
        help=(
            "Accept a nonzero redundant_copper_* / via_dangling count remaining after "
            "cleanup; the reason is mandatory and is recorded in README.txt and the "
            "manifest.  Repeatable"
        ),
    )
    parser.add_argument(
        "--known-issue",
        dest="known_issue",
        action="append",
        default=[],
        metavar="N:SUMMARY:KIND",
        help=(
            "Record an open issue against the board (repeatable). KIND is defect, "
            "exception or advisory; an open defect makes the board not ready. "
            "Append :rule@pad[,rule@pad] (e.g. via_at_pad_edge@R3-2) to name the exact "
            "kct check warning findings it accounts for. Recorded issues are carried forward until resolved."
        ),
    )
    parser.add_argument(
        "--resolve-known-issue",
        dest="resolve_known_issue",
        action="append",
        default=[],
        metavar="N",
        help="Drop a recorded known issue (repeatable), e.g. once its fix has landed.",
    )
    parser.add_argument(
        "--include-tht",
        action="store_true",
        help="Accept through-hole parts in the CPL (only SMT-only fabs exclude them by default)",
    )
    parser.add_argument(
        "--no-archive",
        action="store_true",
        help="Skip building output/manufacturing.zip",
    )
    parser.add_argument(
        "--hv-net-class",
        default="HV",
        help="Net-class name identifying high-voltage nets (default: HV)",
    )
    parser.add_argument(
        "--hv-min",
        dest="hv_min",
        type=float,
        default=None,
        help=(
            "Manual required creepage (surface-path) distance in mm (phase-1). "
            "When combined with --hv-standard the stricter creepage bound governs."
        ),
    )
    parser.add_argument(
        "--hv-standard",
        dest="hv_standard",
        choices=["iec60664", "iec62368"],
        default=None,
        help=(
            "Derive the required creepage AND clearance from an IEC standard "
            "table (iec60664 / iec62368) instead of --hv-min. Requires "
            "--hv-working-voltage and --hv-pollution-degree. Engineering aid, "
            "NOT a certification."
        ),
    )
    parser.add_argument(
        "--hv-working-voltage",
        dest="hv_working_voltage",
        type=float,
        default=None,
        help="RMS working voltage in volts (required with --hv-standard).",
    )
    parser.add_argument(
        "--hv-pollution-degree",
        dest="hv_pollution_degree",
        type=int,
        choices=[1, 2, 3],
        default=None,
        help="IEC pollution degree 1/2/3 (required with --hv-standard).",
    )
    parser.add_argument(
        "--hv-material-group",
        dest="hv_material_group",
        choices=["I", "II", "IIIa", "IIIb"],
        default="IIIa",
        help="Insulation material group by CTI (default: IIIa, conservative for FR-4).",
    )
    add_readiness_voltage_map(parser, dest="voltage_map")
    parser.add_argument(
        "--waive-same-footprint",
        dest="hv_waive_same_footprint",
        action="store_true",
        help="With --voltage-map: waive component-internal (same-footprint) HV pairs, listed in evidence.",
    )
    parser.add_argument(
        "--waive-attach-zone",
        dest="hv_waive_attach_zone",
        action="store_true",
        help="With --voltage-map: waive attach-zone HV pairs whose residual copper clears, listed in evidence.",
    )
    parser.add_argument(
        "--fill-tolerance",
        type=float,
        default=DEFAULT_FILL_TOLERANCE_MM2,
        help=(
            "Per-layer filled-copper area tolerance in mm^2 for the "
            f"saved-vs-refilled equivalence check (default: {DEFAULT_FILL_TOLERANCE_MM2})"
        ),
    )
    parser.add_argument(
        "--merge-lcsc-from",
        dest="merge_lcsc_from",
        metavar="PATH",
        default=None,
        help=(
            "With --generate: merge verified LCSC numbers from a previous BOM CSV, "
            "as `kct export --merge-lcsc-from` does; the source is recorded in the report"
        ),
    )
    parser.add_argument(
        "--quantity",
        dest="quantity",
        type=int,
        metavar="N",
        default=None,
        help=(
            "Boards in the order, for the LCSC stock check (default: 5, JLCPCB's minimum PCBA "
            "order); same semantics as `kct export --boards`. With --verify the bundle's recorded "
            "per-part stock is re-evaluated at this size; recorded in the report and README.txt"
        ),
    )
    parser.add_argument(
        "--inventory-covered",
        dest="inventory_covered",
        metavar="C123,C456",
        default=None,
        help=(
            "Comma-separated LCSC catalog ids held in your own fab parts inventory; they are "
            "excluded from the stock shortfall verdict and listed as not stock-verified. Explicit "
            "only, never inferred; same as `kct submit-jlcpcb --inventory-covered`. Recorded in the "
            "report and README.txt"
        ),
    )
    parser.add_argument(
        "--skip-cleanup",
        dest="skip_cleanup",
        action="store_true",
        help=(
            "Skip the exact-duplicate copper cleanup (pcb dedupe) that otherwise runs "
            "before the checks; the skip is recorded in the report and README.txt"
        ),
    )
    parser.add_argument(
        "--skip-fiducials",
        dest="skip_fiducials",
        action="store_true",
        help=(
            "Skip adding global fiducials (pcb add-fiducials) during --generate; "
            "the skip is recorded in the report and README.txt"
        ),
    )
    parser.add_argument(
        "--skip-board-info",
        dest="skip_board_info",
        action="store_true",
        help=(
            "Skip adding the board-ID silkscreen text (pcb add-board-info) during "
            "--generate; the skip is recorded in the report and README.txt"
        ),
    )
    parser.add_argument(
        "--no-silk-fix",
        dest="no_silk_fix",
        action="store_true",
        help=(
            "Skip the default silk legalisation pass (legalize_silk) that "
            "--generate otherwise runs on the staged board before the checks, "
            "plots and hashes consume it (Issue #9799). Verify never mutates."
        ),
    )
    parser.add_argument(
        "--checked-at",
        dest="checked_at",
        default=None,
        metavar="ISO",
        help=(
            "Timestamp to record as checked_at and as each native DRC report's date "
            "(default: now). Fix it to reproduce evidence byte-for-byte."
        ),
    )
    add_format_flag(parser)


def main(argv: list[str] | None = None, engines: Engines | None = None) -> int:
    """Entry point for ``kct readiness``.

    Exit code is ``0`` only for a ``ready`` verdict; every incomplete or failing
    gate exits non-zero.  There is deliberately no flag that produces ``ready``
    on a partial run.
    """
    args = build_parser().parse_args(argv)
    return run_from_args(args, engines=engines)


def run_from_args(args: argparse.Namespace, engines: Engines | None = None) -> int:
    """Shared dispatch body for both the standalone and unified CLI paths."""
    as_json = getattr(args, "format", "text") == FORMAT_JSON
    options, error = resolve_options(args)
    if options is None:
        payload = {
            "command": "readiness",
            "success": False,
            "error": error,
            "status": STATUS_UNVERIFIED,
        }
        if as_json:
            emit_json(payload)
        else:
            print(f"error: {error}", file=sys.stderr)
        return 2

    try:
        with stdout_to_stderr_when(as_json):
            if engines is None:
                # Issue #6962: production engines run on the pinned toolchain
                # (isolated library tables, qualified kicad-cli version).
                with evidence_toolchain(mounts=[options.root]):
                    result = run_readiness(options, engines)
            else:
                result = run_readiness(options, engines)
    except (KiCadEnvironmentError, EvidenceEnvironmentError, ReadinessPublicationBusy) as exc:
        if isinstance(exc, KiCadEnvironmentError):
            error = f"KiCad environment refused; no evidence written: {exc}"
            failure_status, exit_code = STATUS_UNVERIFIED, 2
        elif isinstance(exc, EvidenceEnvironmentError):
            error = f"Evidence environment refused; no evidence written: {exc}"
            failure_status, exit_code = STATUS_UNVERIFIED, 2
        else:
            error = str(exc)
            failure_status, exit_code = STATUS_BLOCKED, 1
        if as_json:
            emit_json(
                {
                    "command": "readiness",
                    "success": False,
                    "error": error,
                    "status": failure_status,
                }
            )
        else:
            print(f"error: {error}", file=sys.stderr)
        return exit_code

    if as_json:
        emit_json(
            {
                "command": "readiness",
                "board": str(options.board_dir),
                "pcb": str(options.pcb),
                "mode": options.mode,
                "manufacturer": options.manufacturer,
                "report_path": str(result.report_path),
                "readiness": result.report,
                "success": result.exit_code == 0,
            }
        )
    else:
        _print_report(result, options)
    return result.exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
