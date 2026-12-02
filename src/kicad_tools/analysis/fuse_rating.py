"""Screen declared available fault current against documented fuse breaking capacity.

Run ``python -m kicad_tools.analysis.fuse_rating declaration.json``. Available
fault current, service conditions, and interrupting ratings must be explicitly
declared and reviewed by the caller; nothing is simulated from circuit topology,
inferred from upstream fuse nameplates, or scraped from component catalogs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from kicad_tools.schema.schematic import Schematic

CurrentType = Literal["ac", "dc"]
CurrentBasis = Literal["symmetrical_rms", "asymmetrical_rms", "peak", "dc_prospective"]
SourceScope = Literal["complete", "source_only", "partial"]

_AC_ONLY_BASES = frozenset({"symmetrical_rms", "asymmetrical_rms"})
_DC_ONLY_BASES = frozenset({"dc_prospective"})


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def supported_numeric_range(cls, value: Any) -> Any:
        # Bound every nonzero numeric input before comparison/arithmetic to avoid
        # float underflow/overflow false passes, matching resistor_rating.py.
        def check(item: Any) -> None:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                magnitude = abs(item)
                if magnitude > 1e20 or (0 < magnitude < 1e-20) or not math.isfinite(item):
                    raise ValueError("nonzero numeric inputs must have magnitude in [1e-20, 1e20]")
            elif isinstance(item, dict):
                for child in item.values():
                    check(child)
            elif isinstance(item, (list, tuple)):
                for child in item:
                    check(child)

        check(value)
        return value


class Evidence(Record):
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Provenance(Record):
    source: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)
    reviewed_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class FrequencyApplicability(Record):
    """Cited evidence establishing breaking-capacity applicability at additional AC frequencies."""

    applies_to_frequencies_hz: list[float] = Field(min_length=1)
    basis: str = Field(min_length=1)
    provenance: Provenance
    evidence: Evidence | None = None

    @model_validator(mode="after")
    def positive_frequencies(self) -> FrequencyApplicability:
        if any(f <= 0 for f in self.applies_to_frequencies_hz):
            raise ValueError("applies_to_frequencies_hz values must be positive")
        return self


class SeriesCoordinationEvidence(Record):
    """Cited manufacturer or test evidence for series interruption with an upstream device."""

    basis: str = Field(min_length=1)
    provenance: Provenance
    evidence: Evidence | None = None


class UpstreamProtection(Record):
    """Declared upstream protective device.

    An upstream current rating nameplate alone supplies no fault-current limit.
    """

    reference: str = Field(min_length=1)
    mpn: str | None = Field(default=None, min_length=1)
    rated_current_a: float = Field(gt=0)
    relies_on_upstream: bool = True
    series_coordination: SeriesCoordinationEvidence | None = None
    notes: str | None = None


class BreakingCapacityRating(Record):
    """Documented interrupting rating and conditions for an ordered fuse part."""

    mpn: str = Field(min_length=1)
    breaking_capacity_a: float | None = Field(default=None, gt=0)
    current_type: CurrentType | None = None
    current_basis: CurrentBasis | None = None
    voltage_v: float | None = Field(default=None, gt=0)
    rated_frequencies_hz: list[float] | None = None
    power_factor: float | None = Field(default=None, gt=0, le=1)
    time_constant_ms: float | None = Field(default=None, ge=0)
    provenance: Provenance | None = None
    document: Evidence | None = None
    frequency_applicability: list[FrequencyApplicability] = Field(default_factory=list)
    conditions_missing: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_rating_conditions(self) -> BreakingCapacityRating:
        if self.rated_frequencies_hz is not None and any(f <= 0 for f in self.rated_frequencies_hz):
            raise ValueError("rated_frequencies_hz values must be positive")
        if self.current_type == "ac":
            if self.current_basis in _DC_ONLY_BASES:
                raise ValueError("dc_prospective current_basis is not valid for an AC rating")
            if self.time_constant_ms is not None:
                raise ValueError("time_constant_ms is only valid for DC ratings")
        elif self.current_type == "dc":
            if self.current_basis in _AC_ONLY_BASES:
                raise ValueError(f"{self.current_basis} current_basis is not valid for a DC rating")
            if self.rated_frequencies_hz is not None:
                raise ValueError("rated_frequencies_hz is only valid for AC ratings")
            if self.power_factor is not None:
                raise ValueError("power_factor is only valid for AC ratings")
            if self.frequency_applicability:
                raise ValueError("frequency_applicability is only valid for AC ratings")
        return self


class FaultCurrentCase(Record):
    """Single declared fault-current source case at a fuse location."""

    case_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    available_fault_current_a: float = Field(gt=0)
    current_type: CurrentType
    current_basis: CurrentBasis
    voltage_v: float = Field(gt=0)
    frequency_hz: float | None = Field(default=None, gt=0)
    power_factor: float | None = Field(default=None, gt=0, le=1)
    time_constant_ms: float | None = Field(default=None, ge=0)
    source_scope: SourceScope = "complete"
    unaccounted_contributions: list[str] = Field(default_factory=list)
    upstream_protection: UpstreamProtection | None = None
    assumptions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_service_conditions(self) -> FaultCurrentCase:
        if self.current_type == "ac":
            if self.current_basis in _DC_ONLY_BASES:
                raise ValueError("dc_prospective current_basis is not valid for an AC case")
            if self.time_constant_ms is not None:
                raise ValueError("time_constant_ms is only valid for DC cases")
        else:
            if self.current_basis in _AC_ONLY_BASES:
                raise ValueError(f"{self.current_basis} current_basis is not valid for a DC case")
            if self.frequency_hz is not None:
                raise ValueError("frequency_hz is only valid for AC cases")
            if self.power_factor is not None:
                raise ValueError("power_factor is only valid for AC cases")
        return self


class Fuse(Record):
    """Ordered fuse subject, its documented interrupting rating, and fault cases."""

    reference: str = Field(min_length=1)
    mpn: str = Field(min_length=1)
    description: str | None = None
    topology_notes: list[str] = Field(default_factory=list)
    rating: BreakingCapacityRating
    upstream_protection: UpstreamProtection | None = None
    cases: list[FaultCurrentCase] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_cases(self) -> Fuse:
        ids = [c.case_id for c in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError(f"case_id values must be unique for fuse {self.reference}")
        return self


class FuseDeclaration(Record):
    """Top-level opt-in declaration binding schematic identity and fuse fault cases."""

    schema_version: Literal[1]
    schematic: Evidence
    fuses: list[Fuse] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_references(self) -> FuseDeclaration:
        refs = [f.reference for f in self.fuses]
        if len(refs) != len(set(refs)):
            raise ValueError("fuse references must be unique")
        return self


def _bound_path(evidence: Evidence, base: Path) -> Path:
    path = (base / evidence.path).resolve()
    if Path(evidence.path).is_absolute() or not path.is_relative_to(base.resolve()):
        raise ValueError(f"evidence must remain relative to the sidecar: {evidence.path}")
    if hashlib.sha256(path.read_bytes()).hexdigest() != evidence.sha256:
        raise ValueError(f"stale evidence: {evidence.path}")
    return path


def _status(failures: list[str], missing: list[str]) -> str:
    return "fail" if failures else "incomplete" if missing else "pass"


def _fmt_num(value: float) -> str:
    return f"{value:g}"


def _fmt_freqs(freqs: list[float]) -> str:
    return "/".join(_fmt_num(f) for f in freqs) + " Hz"


def _freq_matches(target_hz: float, frequencies_hz: list[float]) -> bool:
    return any(math.isclose(target_hz, f, rel_tol=1e-9, abs_tol=1e-9) for f in frequencies_hz)


def _format_reason(
    *,
    fuse: Fuse,
    case: FaultCurrentCase,
    status: str,
    outcome: str,
    comparable: bool,
    failures: list[str],
    missing: list[str],
) -> str:
    avail_str = f"{_fmt_num(case.available_fault_current_a)} A"
    rating_a = fuse.rating.breaking_capacity_a
    cap_str = f"{_fmt_num(rating_a)} A" if rating_a is not None else "unspecified"
    scope_tag = " (source-only estimate)" if case.source_scope == "source_only" else ""
    subject = f"{fuse.reference} ({fuse.mpn})"

    if status == "fail":
        base = (
            f"Insufficient breaking capacity for {subject}: declared {avail_str}{scope_tag} "
            f"exceeds documented {cap_str} rating"
        )
        if missing:
            return f"{base}; additional missing evidence: {'; '.join(missing)}"
        return base + "."

    if status == "incomplete":
        if comparable:
            return (
                f"Incomplete evidence for {subject}: known {avail_str}{scope_tag} does not exceed "
                f"documented {cap_str} rating, but pass is precluded by: {'; '.join(missing)}."
            )
        return (
            f"Incomplete or non-comparable evidence for {subject} "
            f"(declared {avail_str}{scope_tag} vs rating {cap_str}): {'; '.join(missing)}."
        )

    if outcome == "meets_rating":
        return (
            f"Declared {avail_str}{scope_tag} equals documented {cap_str} breaking capacity "
            f"for {subject} under applicable conditions."
        )
    return (
        f"Declared {avail_str}{scope_tag} is within documented {cap_str} breaking capacity "
        f"for {subject} under applicable conditions."
    )


def evaluate_declaration(sidecar: str | Path) -> dict[str, Any]:
    """Evaluate a fuse fault-current declaration and return a structured screening report.

    Malformed schemas raise ``ValueError``; missing, stale, or non-comparable
    evidence returns ``status="incomplete"``. A ``pass`` covers only the declared
    fault-current cases and cited rating conditions.
    """
    path = Path(sidecar)
    raw = path.read_bytes()
    declaration = FuseDeclaration.model_validate_json(raw)
    base = path.parent

    schematic_missing: list[str] = []
    identities: dict[str, str | None] = {}
    ambiguous_references: set[str] = set()
    try:
        schematic_path = _bound_path(declaration.schematic, base)
        sch = Schematic.load(schematic_path)
        for symbol in sch.symbols:
            if symbol.reference in identities:
                ambiguous_references.add(symbol.reference)
            identities[symbol.reference] = symbol.get_property("MPN")
    except (OSError, ValueError) as exc:
        schematic_missing.append(str(exc))

    rows: list[dict[str, Any]] = []
    for fuse in declaration.fuses:
        subject_missing = list(schematic_missing)
        if not schematic_missing:
            if fuse.reference in ambiguous_references:
                subject_missing.append(f"ambiguous schematic reference: {fuse.reference}")
            elif fuse.reference not in identities:
                subject_missing.append(f"schematic reference not found: {fuse.reference}")
            elif identities[fuse.reference] != fuse.mpn:
                subject_missing.append(f"schematic MPN missing or mismatched for {fuse.reference}")

        rating = fuse.rating
        rating_missing: list[str] = []
        if rating.mpn != fuse.mpn:
            rating_missing.append(
                f"rating evidence is for a different ordered part ({rating.mpn} != {fuse.mpn})"
            )
        if rating.provenance is None:
            rating_missing.append("rating provenance/evidence missing")
        if rating.document is not None:
            try:
                _bound_path(rating.document, base)
            except (OSError, ValueError) as exc:
                rating_missing.append(str(exc))
        if rating.breaking_capacity_a is None:
            rating_missing.append("rating breaking_capacity_a missing")
        if rating.current_type is None:
            rating_missing.append("rating current_type (AC/DC) missing")
        if rating.current_basis is None:
            rating_missing.append("rating current_basis missing")
        if rating.voltage_v is None:
            rating_missing.append("rating voltage_v missing")
        if rating.current_type == "ac" and not rating.rated_frequencies_hz:
            rating_missing.append("rating AC frequency condition missing")
        for cond in rating.conditions_missing:
            rating_missing.append(f"missing rating condition: {cond}")

        valid_freq_evidence: list[FrequencyApplicability] = []
        freq_evidence_errors: list[str] = []
        for fa in rating.frequency_applicability:
            if fa.evidence is not None:
                try:
                    _bound_path(fa.evidence, base)
                except (OSError, ValueError) as exc:
                    freq_evidence_errors.append(str(exc))
                    continue
            valid_freq_evidence.append(fa)

        for case in fuse.cases:
            applicability_missing = list(subject_missing) + list(rating_missing)
            coverage_missing: list[str] = []
            qualifications: list[str] = []
            failures: list[str] = []

            if case.current_type == "ac" and case.frequency_hz is None:
                applicability_missing.append("service AC frequency_hz missing")
            if rating.current_type is not None and case.current_type != rating.current_type:
                applicability_missing.append(
                    f"AC/DC basis mismatch: service is {case.current_type.upper()} "
                    f"but rating is {rating.current_type.upper()}"
                )
            if rating.current_basis is not None and case.current_basis != rating.current_basis:
                applicability_missing.append(
                    f"current basis mismatch: service is {case.current_basis} "
                    f"but rating is {rating.current_basis}"
                )
            if rating.voltage_v is not None and case.voltage_v > rating.voltage_v:
                applicability_missing.append(
                    f"unsupported voltage: service {_fmt_num(case.voltage_v)} V "
                    f"exceeds rating {_fmt_num(rating.voltage_v)} V"
                )

            if (
                case.current_type == "ac"
                and rating.current_type == "ac"
                and case.frequency_hz is not None
                and rating.rated_frequencies_hz
            ):
                if not _freq_matches(case.frequency_hz, rating.rated_frequencies_hz):
                    covering = next(
                        (
                            fa
                            for fa in valid_freq_evidence
                            if _freq_matches(case.frequency_hz, fa.applies_to_frequencies_hz)
                        ),
                        None,
                    )
                    if covering is not None:
                        qualifications.append(
                            f"rating stated at {_fmt_freqs(rating.rated_frequencies_hz)}; "
                            f"{_fmt_num(case.frequency_hz)} Hz applicability cited via "
                            f"{covering.basis} ({covering.provenance.source})"
                        )
                    else:
                        applicability_missing.extend(freq_evidence_errors)
                        qualifications.append(
                            f"rating is qualified only at {_fmt_freqs(rating.rated_frequencies_hz)}; "
                            f"no evidence establishes applicability at "
                            f"{_fmt_num(case.frequency_hz)} Hz service"
                        )
                        applicability_missing.append(
                            f"frequency qualification: rating stated only at "
                            f"{_fmt_freqs(rating.rated_frequencies_hz)}, no valid evidence "
                            f"covering {_fmt_num(case.frequency_hz)} Hz service"
                        )

            if case.current_type == "ac" and rating.power_factor is not None:
                if case.power_factor is None:
                    applicability_missing.append("service AC power factor missing for rated limit")
                elif case.power_factor < rating.power_factor:
                    applicability_missing.append(
                        f"unsupported AC power factor: service {_fmt_num(case.power_factor)} "
                        f"is more inductive than rating {_fmt_num(rating.power_factor)}"
                    )
            if case.current_type == "dc" and rating.time_constant_ms is not None:
                if case.time_constant_ms is None:
                    applicability_missing.append("service DC time constant missing for rated limit")
                elif case.time_constant_ms > rating.time_constant_ms:
                    applicability_missing.append(
                        f"unsupported DC time constant: service {_fmt_num(case.time_constant_ms)} ms "
                        f"exceeds rating {_fmt_num(rating.time_constant_ms)} ms"
                    )

            source_only_estimate = case.source_scope == "source_only"
            if source_only_estimate:
                qualifications.append(
                    "source-only estimate: declared available fault current reflects "
                    "the modeled source alone"
                )
            elif case.source_scope == "partial":
                qualifications.append(
                    "partial source estimate: declared available fault current excludes "
                    "unaccounted contributions"
                )
                if not case.unaccounted_contributions:
                    coverage_missing.append(
                        "partial fault-current estimate: unaccounted source contributions "
                        "are not quantified"
                    )

            for contrib in case.unaccounted_contributions:
                coverage_missing.append(f"unaccounted source contribution: {contrib}")

            upstream = (
                case.upstream_protection
                if case.upstream_protection is not None
                else fuse.upstream_protection
            )
            upstream_summary: dict[str, Any] | None = None
            if upstream is not None:
                upstream_summary = {
                    "reference": upstream.reference,
                    "mpn": upstream.mpn,
                    "rated_current_a": upstream.rated_current_a,
                    "relies_on_upstream": upstream.relies_on_upstream,
                    "fault_current_limit_supplied": None,
                    "series_coordination": (
                        upstream.series_coordination.model_dump()
                        if upstream.series_coordination is not None
                        else None
                    ),
                    "notes": upstream.notes,
                }
                if upstream.relies_on_upstream:
                    if upstream.series_coordination is None:
                        coverage_missing.append(
                            f"missing series-coordination evidence for upstream "
                            f"{upstream.reference} ({_fmt_num(upstream.rated_current_a)} A "
                            f"nameplate alone supplies no fault-current limit)"
                        )
                    else:
                        coord_valid = True
                        if upstream.series_coordination.evidence is not None:
                            try:
                                _bound_path(upstream.series_coordination.evidence, base)
                            except (OSError, ValueError) as exc:
                                coverage_missing.append(str(exc))
                                coord_valid = False
                        if coord_valid:
                            qualifications.append(
                                f"upstream {upstream.reference} "
                                f"({_fmt_num(upstream.rated_current_a)} A) series-coordination "
                                f"cited via {upstream.series_coordination.basis}; upstream "
                                f"nameplate supplies no fault-current limit"
                            )
                else:
                    qualifications.append(
                        f"upstream {upstream.reference} ({_fmt_num(upstream.rated_current_a)} A "
                        f"nameplate) noted for context only; not relied upon for series interruption"
                    )

            comparable = len(applicability_missing) == 0 and rating.breaking_capacity_a is not None
            all_missing = applicability_missing + coverage_missing
            margin_a: float | None = None
            if comparable:
                assert rating.breaking_capacity_a is not None
                margin_a = rating.breaking_capacity_a - case.available_fault_current_a
                if case.available_fault_current_a > rating.breaking_capacity_a:
                    failures.append(
                        f"insufficient breaking capacity: declared "
                        f"{_fmt_num(case.available_fault_current_a)} A exceeds rated "
                        f"{_fmt_num(rating.breaking_capacity_a)} A"
                    )

            status = _status(failures, all_missing)
            if status == "fail":
                outcome = "insufficient_capacity"
            elif status == "incomplete":
                outcome = "incomplete_evidence"
            elif (
                rating.breaking_capacity_a is not None
                and case.available_fault_current_a == rating.breaking_capacity_a
            ):
                outcome = "meets_rating"
            else:
                outcome = "within_rating"

            reason = _format_reason(
                fuse=fuse,
                case=case,
                status=status,
                outcome=outcome,
                comparable=comparable,
                failures=failures,
                missing=all_missing,
            )

            rows.append(
                {
                    "reference": fuse.reference,
                    "mpn": fuse.mpn,
                    "case": case.case_id,
                    "description": case.description,
                    "available_fault_current_a": case.available_fault_current_a,
                    "breaking_capacity_a": rating.breaking_capacity_a,
                    "margin_a": margin_a,
                    "source_scope": case.source_scope,
                    "source_only_estimate": source_only_estimate,
                    "service_conditions": {
                        "current_type": case.current_type,
                        "current_basis": case.current_basis,
                        "voltage_v": case.voltage_v,
                        "frequency_hz": case.frequency_hz,
                        "power_factor": case.power_factor,
                        "time_constant_ms": case.time_constant_ms,
                    },
                    "rating_conditions": {
                        "current_type": rating.current_type,
                        "current_basis": rating.current_basis,
                        "voltage_v": rating.voltage_v,
                        "rated_frequencies_hz": rating.rated_frequencies_hz,
                        "power_factor": rating.power_factor,
                        "time_constant_ms": rating.time_constant_ms,
                        "conditions_missing": rating.conditions_missing,
                    },
                    "rating_evidence": {
                        "mpn": rating.mpn,
                        "provenance": (
                            rating.provenance.model_dump()
                            if rating.provenance is not None
                            else None
                        ),
                        "document": (
                            rating.document.model_dump() if rating.document is not None else None
                        ),
                        "frequency_applicability": [
                            fa.model_dump() for fa in rating.frequency_applicability
                        ],
                    },
                    "upstream_protection": upstream_summary,
                    "unaccounted_contributions": case.unaccounted_contributions,
                    "topology_notes": fuse.topology_notes,
                    "assumptions": case.assumptions,
                    "comparable": comparable,
                    "status": status,
                    "outcome": outcome,
                    "reason": reason,
                    "failures": failures,
                    "missing": all_missing,
                    "qualifications": qualifications,
                }
            )

    statuses = [r["status"] for r in rows]
    return {
        "schema_version": 1,
        "status": (
            "fail" if "fail" in statuses else "incomplete" if "incomplete" in statuses else "pass"
        ),
        "sidecar_sha256": hashlib.sha256(raw).hexdigest(),
        "bindings": {
            "schematic": declaration.schematic.model_dump(),
        },
        "rows": rows,
        "scope": (
            "Screens declared available fault current against documented fuse breaking capacity "
            "only; does not perform fault simulation, series-coordination calculation, or "
            "hardware qualification."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("declaration", type=Path)
    args = parser.parse_args(argv)
    try:
        report = evaluate_declaration(args.declaration)
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "incomplete", "error": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return {"pass": 0, "fail": 1, "incomplete": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
