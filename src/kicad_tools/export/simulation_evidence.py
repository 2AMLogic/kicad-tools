"""Revision-bound simulation limits and fault-case evidence for a manufacturing export.

Copper DRC cannot see circuit operating limits (an optocoupler driven past its
datasheet RMS current, a gate-feed resistor over its power rating).  A project
may therefore *declare* simulation cases beside its board, and an external
producer (ngspice, a lab script, ...) supplies a result record for each.  The
exporter only **reads** those files: it never runs a simulator or a project
command, parses no waveforms and converts no units.

Declaration -- ``<board stem>.simulations.json`` next to the PCB::

    {"cases": [{
        "name": "fault-installed-ballast",
        "deck": "sim/fault.cir",
        "result": "sim/fault.result.json",
        "quantity": "optotriac_irms",
        "unit": "mA",
        "upper": 100,
        "inputs": ["sim/models/opto.lib"]
    }]}

Each case needs ``name``, project-relative ``deck`` and ``result`` paths,
``quantity``, ``unit`` and an inclusive ``upper`` and/or ``lower`` bound.
``inputs`` optionally lists further project-relative files the deck needs.

Result record, written by the producer::

    {"case": "fault-installed-ballast", "quantity": "optotriac_irms",
     "unit": "mA", "value": 85.6, "deck_sha256": "<sha256 of the deck bytes>",
     "inputs": {"sim/models/opto.lib": "<sha256>"}}

The result's input paths must match the declaration. The producer's digests
are compared with the *current* bytes before the limit
is evaluated, so an obsolete measurement can never pass.  Verdicts, kept
separate from native DRC:

``pass``          measured value within the bound, tested inputs current
``out_of_range``  measured value violates the bound
``stale``         a tested input digest differs from the current bytes
``missing``       the declared deck or result file does not exist
``invalid``       declaration or record is malformed, mismatched or non-finite
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PASS = "pass"
OUT_OF_RANGE = "out_of_range"
STALE = "stale"
MISSING = "missing"
INVALID = "invalid"

#: Bundle sub-directory holding the packaged evidence.
EVIDENCE_DIR = "simulation"
#: The declaration's own member under :data:`EVIDENCE_DIR`; a case name may not
#: be this, because each case's files live under ``simulation/<name>/``.
DECLARATION_MEMBER = "declaration.json"
DECLARATION_SUFFIX = ".simulations.json"

_MAX_JSON_BYTES = 1 << 20
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def declaration_path(pcb_path: Path) -> Path:
    """Where a board's optional simulation declaration lives."""
    return pcb_path.with_name(pcb_path.stem + DECLARATION_SUFFIX)


@dataclass
class CaseVerdict:
    """The evaluated outcome of one declared case."""

    name: str
    status: str
    quantity: str = ""
    unit: str = ""
    upper: float | None = None
    lower: float | None = None
    measured: float | None = None
    diagnostic: str = ""
    tested_sha256: dict[str, str] = field(default_factory=dict)
    current_sha256: dict[str, str] = field(default_factory=dict)
    #: bundle-relative path -> bytes to package for this case
    evidence: dict[str, bytes] = field(default_factory=dict)

    def to_dict(self, packaged: Collection[str] | None = None) -> dict[str, Any]:
        """Verdict as recorded in the manifest.

        ``packaged`` is the set of bundle-relative paths that reached the
        bundle; the ``evidence`` list is limited to it (Issue #10539).
        """
        d: dict[str, Any] = {"name": self.name, "status": self.status}
        if self.quantity:
            d["quantity"] = self.quantity
            d["unit"] = self.unit
        if self.upper is not None:
            d["upper"] = self.upper
        if self.lower is not None:
            d["lower"] = self.lower
        if self.measured is not None:
            d["measured"] = self.measured
        if self.diagnostic:
            d["diagnostic"] = self.diagnostic
        if self.tested_sha256:
            d["tested_sha256"] = dict(self.tested_sha256)
        if self.current_sha256:
            d["current_sha256"] = dict(self.current_sha256)
        d["evidence"] = sorted(rel for rel in self.evidence if packaged is None or rel in packaged)
        return d

    def describe(self) -> str:
        """One human-readable review row."""
        label = self.status.upper().replace("_", " ")
        if self.measured is not None and self.quantity:
            bound = " and ".join(
                part
                for part in (
                    f">= {self.lower:g} {self.unit}" if self.lower is not None else "",
                    f"<= {self.upper:g} {self.unit}" if self.upper is not None else "",
                )
                if part
            )
            line = (
                f"[{label}] {self.name}: {self.quantity} = {self.measured:g} {self.unit}"
                f" (limit {bound})"
            )
        else:
            line = f"[{label}] {self.name}"
            if self.quantity:
                line += f": {self.quantity} ({self.unit})"
        if self.diagnostic:
            line += f" -- {self.diagnostic}"
        return line


@dataclass
class SimulationEvidence:
    """All declared cases of one export plus the declaration bytes."""

    declaration_name: str
    declaration_bytes: bytes | None = None
    cases: list[CaseVerdict] = field(default_factory=list)
    diagnostic: str = ""

    @property
    def counts(self) -> dict[str, int]:
        out = {PASS: 0, OUT_OF_RANGE: 0, STALE: 0, MISSING: 0, INVALID: 0}
        for case in self.cases:
            out[case.status] += 1
        return out

    def evidence_files(self) -> dict[str, bytes]:
        """Everything to package, keyed by bundle-relative POSIX path."""
        files: dict[str, bytes] = {}
        if self.declaration_bytes is not None:
            files[f"{EVIDENCE_DIR}/{DECLARATION_MEMBER}"] = self.declaration_bytes
        for case in self.cases:
            files.update(case.evidence)
        return files

    def to_dict(self, packaged: Collection[str] | None = None) -> dict[str, Any]:
        """Verdicts as recorded in the manifest.

        ``packaged`` is the set of bundle-relative paths that reached the
        bundle, so the manifest never lists a file that was not written
        (Issue #10539).
        """
        declaration = f"{EVIDENCE_DIR}/{DECLARATION_MEMBER}"
        d: dict[str, Any] = {
            "declaration": declaration
            if self.declaration_bytes is not None and (packaged is None or declaration in packaged)
            else None,
            "summary": self.counts,
            "cases": [c.to_dict(packaged) for c in self.cases],
        }
        if self.diagnostic:
            d["diagnostic"] = self.diagnostic
        return d

    def warning_lines(self) -> list[str]:
        lines = []
        if self.diagnostic:
            lines.append(f"Simulation evidence: {self.diagnostic}")
        lines.extend(f"Simulation evidence {c.describe()}" for c in self.cases if c.status != PASS)
        return lines


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite_float(value: Any, label: str) -> float:
    """Convert *value* to a finite IEEE-754 float, rejecting bools, NaN/Inf and overflow."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} is outside the finite float range") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{label} must be a finite number")
    return numeric


def _project_file(root: Path, rel: Any) -> tuple[str, Path]:
    """Validate a project-relative reference; return ``(posix relpath, resolved path)``.

    Raises ``ValueError`` for anything that is not a plain relative path that
    stays inside the project root after symlinks are resolved.
    """
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
        raise ValueError(f"path {rel!r} is not a project-relative path")
    posix = Path(rel)
    if posix.is_absolute() or ".." in posix.parts or not posix.parts:
        raise ValueError(f"path {rel!r} is outside the project root")
    resolved = (root / posix).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"path {rel!r} is outside the project root")
    return posix.as_posix(), resolved


def _read(path: Path, limit: int | None = None) -> bytes | None:
    if not path.is_file():
        return None
    if limit is not None and path.stat().st_size > limit:
        raise ValueError(f"{path.name} is larger than {limit} bytes")
    return path.read_bytes()


def _load_json(data: bytes, what: str) -> dict:
    try:
        parsed = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{what} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{what} must be a JSON object")
    return parsed


def _reject_constant(token: str) -> float:
    raise ValueError(f"non-finite value {token}")


def _bound(case: dict, key: str) -> float | None:
    if key not in case:
        return None
    return _finite_float(case[key], key)


def _evaluate_case(root: Path, case: Any, index: int) -> CaseVerdict:
    name = case.get("name") if isinstance(case, dict) else None
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return CaseVerdict(
            name=f"case[{index}]",
            status=INVALID,
            diagnostic="case needs a 'name' of letters, digits, '.', '_' or '-'",
        )
    if name == DECLARATION_MEMBER:
        # Issue #10539: ``simulation/<name>/`` would sit under the declaration.
        return CaseVerdict(
            name=name,
            status=INVALID,
            diagnostic=f"case name {DECLARATION_MEMBER!r} is reserved for the packaged declaration",
        )
    verdict = CaseVerdict(name=name, status=INVALID)
    try:
        quantity, unit = case.get("quantity"), case.get("unit")
        if not isinstance(quantity, str) or not quantity or not isinstance(unit, str) or not unit:
            raise ValueError("'quantity' and 'unit' must be non-empty strings")
        verdict.quantity, verdict.unit = quantity, unit
        verdict.upper, verdict.lower = _bound(case, "upper"), _bound(case, "lower")
        if verdict.upper is None and verdict.lower is None:
            raise ValueError("declare an inclusive 'upper' and/or 'lower' bound")
        if (
            verdict.upper is not None
            and verdict.lower is not None
            and verdict.lower > verdict.upper
        ):
            raise ValueError("'lower' bound exceeds 'upper' bound")
        extras = case.get("inputs", [])
        if not isinstance(extras, list):
            raise ValueError("'inputs' must be a list of project-relative paths")
        deck_rel, deck_path = _project_file(root, case.get("deck"))
        result_rel, result_path = _project_file(root, case.get("result"))
        input_refs = [_project_file(root, ref) for ref in extras]
        seen_inputs: set[str] = set()
        for rel, _ in input_refs:
            if rel == deck_rel:
                raise ValueError(f"'inputs' must not repeat the declared deck {deck_rel!r}")
            if rel in seen_inputs:
                raise ValueError(f"'inputs' lists {rel!r} more than once")
            seen_inputs.add(rel)
    except ValueError as exc:
        verdict.diagnostic = str(exc)
        return verdict

    try:
        deck = _read(deck_path)
        record_bytes = _read(result_path, _MAX_JSON_BYTES)
        inputs = {rel: _read(path) for rel, path in input_refs}
    except (OSError, ValueError) as exc:
        verdict.diagnostic = f"cannot read declared file: {exc}"
        return verdict

    def package(rel: str, data: bytes | None) -> None:
        if data is not None:
            verdict.evidence[f"{EVIDENCE_DIR}/{name}/{rel}"] = data

    package(deck_rel, deck)
    package(result_rel, record_bytes)
    for rel, data in inputs.items():
        package(rel, data)
    current = {deck_rel: _sha256(deck)} if deck is not None else {}
    current.update({rel: _sha256(data) for rel, data in inputs.items() if data is not None})
    verdict.current_sha256 = current

    absent = [
        rel
        for rel, data in [(deck_rel, deck), (result_rel, record_bytes), *inputs.items()]
        if data is None
    ]
    try:
        record = (
            _load_json(record_bytes, f"result {result_rel}") if record_bytes is not None else {}
        )
    except ValueError as exc:
        if not absent:
            verdict.diagnostic = str(exc)
            return verdict
        record = {}
    recorded_inputs = record.get("inputs", {})
    undeclared = (
        recorded_inputs.keys() - inputs.keys() if isinstance(recorded_inputs, dict) else set()
    )
    # A readable result identifies extra paths even when declared model bytes are missing.
    if absent and not undeclared:
        verdict.status = MISSING
        verdict.diagnostic = "declared file not found: " + ", ".join(absent)
        return verdict

    try:
        if record.get("case") != name:
            raise ValueError(f"result is for case {record.get('case')!r}, not {name!r}")
        if record.get("quantity") != verdict.quantity:
            raise ValueError(
                f"result quantity {record.get('quantity')!r} != declared {verdict.quantity!r}"
            )
        if record.get("unit") != verdict.unit:
            raise ValueError(f"result unit {record.get('unit')!r} != declared {verdict.unit!r}")
        verdict.measured = _finite_float(record.get("value"), "result 'value'")
        if not isinstance(recorded_inputs, dict):
            raise ValueError("result 'inputs' must map path to sha256")
        if undeclared:
            raise ValueError(
                "result lists undeclared simulation inputs: " + ", ".join(sorted(undeclared))
            )
        deck_digest = record.get("deck_sha256")
        if not isinstance(deck_digest, str) or not _SHA_RE.match(deck_digest):
            raise ValueError(f"result lacks a sha256 digest for tested input {deck_rel}")
        tested: dict[str, str] = {deck_rel: deck_digest}
        for rel, _ in input_refs:
            digest = recorded_inputs.get(rel)
            if not isinstance(digest, str) or not _SHA_RE.match(digest):
                raise ValueError(f"result lacks a sha256 digest for tested input {rel}")
            tested[rel] = digest
    except ValueError as exc:
        verdict.diagnostic = str(exc)
        return verdict

    verdict.tested_sha256 = tested
    changed = [rel for rel, digest in tested.items() if digest != current[rel]]
    if changed:
        verdict.status = STALE
        verdict.diagnostic = "input changed since the result was produced: " + ", ".join(changed)
        return verdict

    measured = verdict.measured
    if (verdict.upper is not None and measured > verdict.upper) or (
        verdict.lower is not None and measured < verdict.lower
    ):
        verdict.status = OUT_OF_RANGE
    else:
        verdict.status = PASS
    return verdict


def collect_simulation_evidence(
    pcb_path: Path, project_root: Path | None = None
) -> SimulationEvidence | None:
    """Evaluate a board's declared simulation cases, or ``None`` when it has none."""
    declaration = declaration_path(pcb_path)
    if not os.path.lexists(declaration):
        return None
    root = (project_root or pcb_path.parent).resolve()
    evidence = SimulationEvidence(declaration_name=declaration.name)
    try:
        resolved_declaration = declaration.resolve()
        if not resolved_declaration.is_relative_to(root):
            raise ValueError("path is outside the project root")
        if not resolved_declaration.is_file():
            raise ValueError("not a regular file")
        evidence.declaration_bytes = _read(resolved_declaration, _MAX_JSON_BYTES)
        assert evidence.declaration_bytes is not None
        parsed = _load_json(evidence.declaration_bytes, declaration.name)
        cases = parsed.get("cases")
        if not isinstance(cases, list) or not cases:
            raise ValueError("'cases' must be a non-empty list")
    except (OSError, ValueError) as exc:
        evidence.diagnostic = f"{declaration.name}: {exc}"
        return evidence

    seen: set[str] = set()
    for index, case in enumerate(cases):
        verdict = _evaluate_case(root, case, index)
        if verdict.name in seen:
            verdict = CaseVerdict(
                name=f"{verdict.name}#{index}",
                status=INVALID,
                diagnostic=f"duplicate case name {verdict.name!r}",
            )
        seen.add(verdict.name)
        evidence.cases.append(verdict)
    return evidence


def readme_lines(
    evidence: SimulationEvidence,
    native_drc: str | None,
    *,
    non_native_drc: tuple[str | None, str] | None = None,
    packaged: Collection[str] | None = None,
) -> list[str]:
    """README section: one row per case, native DRC reported on its own line.

    ``packaged`` is the set of bundle-relative paths that reached the bundle;
    the evidence line is printed only when something did (Issue #10539).
    """
    title = "Simulation evidence (supplied by an external producer; not native DRC):"
    lines = [title, "-" * len(title)]
    if native_drc is not None:
        lines.append(f"  Native DRC: {native_drc}  (independent of the rows below)")
    elif non_native_drc is not None:
        producer, verdict = non_native_drc
        if producer:
            lines.append(
                f"  Native DRC: not provided (preflight read a {producer} report, not kicad-cli)"
                "  (independent of the rows below)"
            )
            lines.append(f"  Preflight DRC ({producer}): {verdict}")
        else:
            lines.append(f"  Native DRC: not run ({verdict})  (independent of the rows below)")
    else:
        lines.append("  Native DRC: not run  (independent of the rows below)")
    if evidence.diagnostic:
        lines.append(f"  INVALID declaration: {evidence.diagnostic}")
    else:
        counts = evidence.counts
        lines.append(
            "  Summary: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items() if n)
        )
    lines.extend(f"  {case.describe()}" for case in evidence.cases)
    bundled = evidence.evidence_files() if packaged is None else packaged
    if bundled:
        lines.append(f"  Evidence files: {EVIDENCE_DIR}/ (hashed in manifest.json)")
    lines.append("")
    return lines
