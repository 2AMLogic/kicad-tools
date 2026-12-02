"""
Parametric value and package validation for LCSC part assignments.

Guards against wrong-part LCSC assignments by comparing the BOM row's
requested value (and chip package, derived from the footprint) against
what is known about the candidate LCSC part (its parametric ``value`` /
``package`` fields, catalog description, and manufacturer part number).

Motivating defects:

- Issue #3590: the enrichment cache fallback assigned C1525 -- a 100nF
  0402 capacitor -- to a 16nF BOM row, and the bad assignment then
  self-perpetuated through the ``merge_lcsc`` CSV read-back on every
  subsequent export.
- Issue #3597: the same C1525 (an 0402 part) was assigned to 100nF rows
  with 0805 footprints -- the *value* matched, but JLCPCB would place a
  part half the size of the pads.  Package validation catches this.

Design notes:

- Value parsing is delegated to :func:`kicad_tools.cost.suggest.parse_component_value`
  (the canonical parser per the #3593 survey) so requested values and
  candidate part values are interpreted with identical semantics.
- BOM-side package extraction is delegated to
  :func:`kicad_tools.cost.suggest.extract_package_from_footprint`.
- Validation is intentionally conservative: a mismatch is only reported
  when BOTH sides parse to a numeric value (or both yield a recognized
  chip package) and they clearly disagree.  Unparseable values and
  unknown packages (ICs, connectors, exotic value strings) are treated
  as "cannot validate" and accepted, so this guard never blocks
  enrichment of parts it does not understand.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse

from ..cost.suggest import (
    ComponentType,
    extract_package_from_footprint,
    parse_component_value,
)

if TYPE_CHECKING:
    from ..cost.suggest import SuggestedPart
    from ..parts.cache import PartsCache
    from ..parts.jlcparts_catalog import JlcpartsCatalog
    from ..parts.models import Part
    from ..schema.bom import BOMItem

logger = logging.getLogger(__name__)

# Relative tolerance for "same nominal value".  Adjacent E12/E24 series
# values differ by >= ~8%, so 5% cleanly separates rounding/formatting
# noise (0.1uF vs 100nF, 4.7k vs 4700) from genuinely different parts
# (16nF vs 100nF).
VALUE_REL_TOLERANCE = 0.05

# Component types whose values we know how to compare numerically.
_NUMERIC_TYPES = frozenset(
    {ComponentType.RESISTOR, ComponentType.CAPACITOR, ComponentType.INDUCTOR}
)

# SI multipliers for capacitor/inductor prefixes (case-insensitive use).
_CL_MULTIPLIERS = {
    "": 1.0,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
}

# Resistor multipliers are case-SENSITIVE in free text ("m" = milli,
# "M" = mega); "k"/"K" are both kilo.
_R_MULTIPLIERS = {
    "": 1.0,
    "m": 1e-3,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}

# Patterns for finding a value token inside a free-text part description
# (e.g. "16V 100nF X7R ±10% 0402 MLCC").  The lookarounds reject tokens
# embedded in part numbers like "GRM155R71H104KE14".
_DESC_PATTERNS: dict[ComponentType, re.Pattern[str]] = {
    ComponentType.CAPACITOR: re.compile(
        r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([pnuµμm]?)F(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    ComponentType.INDUCTOR: re.compile(
        r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([pnuµμm]?)H(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    # No IGNORECASE: m/M distinction matters for resistors.
    ComponentType.RESISTOR: re.compile(
        r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([mkKMG]?)\s*(?:Ω|[Oo]hms?)(?![A-Za-z0-9])"
    ),
}


@dataclass(frozen=True)
class ValueMismatch:
    """A detected disagreement between requested and candidate values."""

    requested_value: str  # BOM row value as written (e.g. "16nF")
    candidate_value: str  # candidate part's value as known (e.g. "100nF")
    requested_si: float  # requested value in SI units (F / H / ohm)
    candidate_si: float  # candidate value in SI units

    def describe(self) -> str:
        """Human-readable one-line description."""
        base = (
            f"part value {self.candidate_value!r} does not match requested {self.requested_value!r}"
        )
        # A NaN candidate SI marks a cross-type disagreement (e.g. a
        # resistor request against a capacitor description, issue #4128):
        # the two values are not numerically comparable, so flag the
        # wrong component type explicitly.
        if math.isnan(self.candidate_si):
            return f"{base} (different component type)"
        return base


@dataclass(frozen=True)
class PackageMismatch:
    """A detected disagreement between footprint and part chip packages."""

    requested_package: str  # from the BOM footprint, e.g. "0805"
    candidate_package: str  # from the part record, e.g. "0402"
    candidate_source: str  # where the part-side package came from

    def describe(self) -> str:
        """Human-readable one-line description."""
        return (
            f"part package {self.candidate_package!r} ({self.candidate_source}) "
            f"does not match footprint package {self.requested_package!r}"
        )


# Union of the mismatch kinds this module can report.  Both expose
# ``describe()`` for logging/reporting.
LcscMismatch = ValueMismatch | PackageMismatch

# Imperial chip-size codes we know how to compare.  Package validation
# is restricted to these: two-terminal chip packages where a size
# disagreement is unambiguous (an 0402 part on 0805 pads is always
# wrong).  IC/connector package comparisons have far more naming
# variation and are out of scope (issue #3597).
CHIP_PACKAGES = frozenset(
    {"01005", "0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2220", "2512"}
)

# Cylindrical MELF bodies: never interchangeable with a rectangular chip.
_NON_CHIP_BODY_RE = re.compile(r"MELF|MM[ABU]-?\d{4}", re.I)

# A chip-size token in free text ("16V 100nF X7R ±10% 0402 MLCC").
# The lookarounds reject tokens embedded in part numbers like
# "RC0805FR-0710KL" or "0805W8F1002T5E" -- those are handled by the
# dedicated MPN decoders below, which understand family conventions.
_DESC_CHIP_RE = re.compile(
    r"(?<![A-Za-z0-9.])(01005|0201|0402|0603|0805|1206|1210|1812|2010|2220|2512)(?![A-Za-z0-9])"
)

# A chip-size token anywhere in a structured ``package`` field
# (LCSC parametric packages are usually exactly "0402", "0805", ...).
_PKG_FIELD_CHIP_RE = re.compile(r"(01005|0201|0402|0603|0805|1206|1210|1812|2010|2220|2512)")

# ---------------------------------------------------------------------------
# MPN size-code decoders.
#
# Local cache records are frequently sparse -- empty ``package``, and a
# description that is just the MPN (the actual #3590/#3597 poison
# record: C1525 cached with package='' and description='CL05B104KO5NNNC').
# Chip-passive part numbers encode the size, per family convention.
# Patterns below were validated against the on-machine parts cache
# (Samsung CL*, Murata GRM/GCM*, TDK C<metric>*, Yageo CC/RC/AC/AF*,
# Ever Ohms CR*, UNI-ROYAL 0805W8*, Taiyo Yuden EMK/LMK*).  Unknown
# families simply decode to nothing (-> cannot validate -> accept).
# ---------------------------------------------------------------------------

# Samsung MLCC: CL05 = 0402, CL10 = 0603, CL21 = 0805, ...
_SAMSUNG_CL_RE = re.compile(r"^CL(\d{2})")
_SAMSUNG_CL_SIZES = {
    "03": "0201",
    "05": "0402",
    "10": "0603",
    "21": "0805",
    "31": "1206",
    "32": "1210",
}

# Murata MLCC (GRM/GCM/GJM): GRM15 = 0402, GRM18 = 0603, GRM21 = 0805, ...
_MURATA_G_M_RE = re.compile(r"^G[A-Z]M(\d{2})")
_MURATA_G_M_SIZES = {
    "03": "0201",
    "15": "0402",
    "18": "0603",
    "21": "0805",
    "31": "1206",
    "32": "1210",
    "55": "2220",
}

# TDK C-series MLCC encodes the METRIC size: C1005 = 0402, C2012 = 0805.
_TDK_C_RE = re.compile(r"^C(1005|1608|2012|3216|3225|4532|5750)(?=[A-Z])")
_METRIC_TO_IMPERIAL = {
    "1005": "0402",
    "1608": "0603",
    "2012": "0805",
    "3216": "1206",
    "3225": "1210",
    "4532": "1812",
    "5750": "2220",
}

# Taiyo Yuden MLCC ([ELU]MK + 3-digit metric short code): LMK212 = 0805.
_TAIYO_YUDEN_RE = re.compile(r"^[A-Z]MK(\d{3})")
_TAIYO_YUDEN_SIZES = {
    "105": "0402",
    "107": "0603",
    "212": "0805",
    "316": "1206",
    "325": "1210",
    "432": "1812",
}

# Literal imperial size embedded right after a 2-letter family prefix:
# Yageo CC0805.../RC0805FR..., Ever Ohms CR0402FF..., Yageo AC/AF....
_PREFIXED_CHIP_RE = re.compile(
    r"^[A-Z]{2}(01005|0201|0402|0603|0805|1206|1210|1812|2010|2220|2512)(?=[A-Z])"
)

# Literal imperial size at the very start: UNI-ROYAL "0805W8F1002T5E",
# FH "0805F104M500NT".
_LEADING_CHIP_RE = re.compile(
    r"^(01005|0201|0402|0603|0805|1206|1210|1812|2010|2220|2512)(?=[A-Z])"
)


def _package_from_mpn(mpn: str) -> tuple[str, str] | None:
    """Decode an imperial chip-size code from a chip-passive MPN.

    Returns (imperial size, human-readable source) or None when the MPN
    does not follow a known family convention.
    """
    if not mpn:
        return None
    mpn = mpn.strip().upper()

    m = _SAMSUNG_CL_RE.match(mpn)
    if m is not None:
        size = _SAMSUNG_CL_SIZES.get(m.group(1))
        if size is not None:
            return size, f"MPN prefix CL{m.group(1)}"
        return None  # known family, unknown size code -- do not guess

    m = _MURATA_G_M_RE.match(mpn)
    if m is not None:
        size = _MURATA_G_M_SIZES.get(m.group(1))
        if size is not None:
            return size, f"MPN prefix {mpn[:3]}{m.group(1)}"
        return None

    m = _TDK_C_RE.match(mpn)
    if m is not None:
        return _METRIC_TO_IMPERIAL[m.group(1)], f"MPN metric size C{m.group(1)}"

    m = _TAIYO_YUDEN_RE.match(mpn)
    if m is not None:
        size = _TAIYO_YUDEN_SIZES.get(m.group(1))
        if size is not None:
            return size, f"MPN prefix {mpn[:3]}{m.group(1)}"
        return None

    m = _PREFIXED_CHIP_RE.match(mpn)
    if m is not None:
        return m.group(1), f"MPN size code in {mpn[:2]}{m.group(1)}"

    m = _LEADING_CHIP_RE.match(mpn)
    if m is not None:
        return m.group(1), f"MPN leading size code {m.group(1)}"

    return None


def _extract_part_chip_package(
    part_package: str,
    part_description: str,
    part_mfr: str,
    *,
    allow_mpn: bool,
) -> tuple[str, str] | None:
    """Determine the candidate part's chip package, if recognizable.

    Returns (imperial size, human-readable source) or None.  Sources in
    priority order: structured ``package`` field, free-text description
    token, MPN family decode (only when ``allow_mpn``; chip-passive MPN
    conventions do not generalize to LEDs/fuses/etc.).
    """
    if part_package:
        m = _PKG_FIELD_CHIP_RE.search(part_package)
        if m is not None:
            return m.group(1), "package field"

    if part_description:
        m = _DESC_CHIP_RE.search(part_description)
        if m is not None:
            return m.group(1), "description"

    if allow_mpn:
        for text in (part_mfr, part_description):
            decoded = _package_from_mpn(text)
            if decoded is not None:
                return decoded

    return None


def find_package_mismatch(
    footprint: str,
    reference: str,
    *,
    part_package: str = "",
    part_description: str = "",
    part_mfr: str = "",
) -> PackageMismatch | None:
    """Compare a BOM row's footprint package against a candidate part's.

    Args:
        footprint: The BOM row footprint (e.g.
            ``"Capacitor_SMD:C_0805_2012Metric"``).
        reference: A reference designator from the row (e.g. ``"C12"``).
            MPN-based package decoding is only trusted for chip passives
            (R/C/L references); other parts rely on the structured
            package field or description.
        part_package: The candidate part's parametric package field.
        part_description: The candidate part's catalog description.
        part_mfr: The candidate part's manufacturer part number.

    Returns:
        A :class:`PackageMismatch` when both sides yield a recognized
        imperial chip size and they differ, otherwise ``None`` (match OR
        cannot validate).
    """
    requested = extract_package_from_footprint(footprint)
    melf = _NON_CHIP_BODY_RE.search(footprint)
    if requested not in CHIP_PACKAGES and melf is None:
        return None  # not a chip footprint -- out of scope, accept

    # MPN size-code conventions are only reliable for chip passives.
    parsed = parse_component_value("", reference)
    allow_mpn = parsed.component_type in _NUMERIC_TYPES

    candidate = _extract_part_chip_package(
        part_package, part_description, part_mfr, allow_mpn=allow_mpn
    )
    if candidate is None:
        return None  # cannot validate -- accept
    candidate_package, source = candidate

    if melf is not None and requested not in CHIP_PACKAGES:
        # A cylindrical MELF body is never a rectangular chip (issue #10424).
        return PackageMismatch(
            requested_package=footprint.split(":")[-1],
            candidate_package=candidate_package,
            candidate_source=source,
        )

    if candidate_package == requested:
        return None

    return PackageMismatch(
        requested_package=requested,
        candidate_package=candidate_package,
        candidate_source=source,
    )


def _extract_from_description(
    description: str, component_type: ComponentType
) -> tuple[float, str] | None:
    """Find a value token of the given type inside a free-text description.

    Returns (SI numeric value, matched text) or None.
    """
    pattern = _DESC_PATTERNS.get(component_type)
    if pattern is None or not description:
        return None
    m = pattern.search(description)
    if m is None:
        return None
    num = float(m.group(1))
    prefix = m.group(2) or ""
    if component_type is ComponentType.RESISTOR:
        num *= _R_MULTIPLIERS.get(prefix, 1.0)
    else:
        num *= _CL_MULTIPLIERS.get(prefix.lower(), 1.0)
    return num, m.group(0).strip()


# EIA 3-digit capacitance code embedded in MLCC manufacturer part
# numbers, e.g. Samsung CL05B"104"K..., Murata GRM155R71H"104"KE14,
# TDK C1005X7R1H"104"K050BB: two significant digits + power-of-ten
# multiplier (in pF), immediately followed by an uppercase tolerance
# letter (J/K/M).  The tolerance-letter anchor and the no-leading-digit
# guard keep size codes like "0402"/"155"/"1005" from being misread.
_MLCC_MPN_CODE = re.compile(r"(?<![0-9])([1-9]\d)([0-6])(?=[JKM](?:[^a-z]|$))")


def _extract_from_capacitor_mpn(text: str) -> tuple[float, str] | None:
    """Decode an EIA capacitance code from an MLCC part number.

    Returns (SI farads, human-readable value string) or None.  This is
    the last-resort fallback for cache records that carry only the MPN
    (the actual #3590 poison record: C1525 cached with value='' and
    description='CL05B104KO5NNNC').
    """
    if not text:
        return None
    m = _MLCC_MPN_CODE.search(text)
    if m is None:
        return None
    picofarads = int(m.group(1)) * 10 ** int(m.group(2))
    farads = picofarads * 1e-12
    if farads >= 1e-6:
        human = f"{farads * 1e6:.3g}uF"
    elif farads >= 1e-9:
        human = f"{farads * 1e9:.3g}nF"
    else:
        human = f"{picofarads:g}pF"
    return farads, f"{human} (MPN code {m.group(1)}{m.group(2)})"


def _description_dominant_type(
    description: str, request_type: ComponentType
) -> ComponentType | None:
    """Detect a *foreign* component type dominating a free-text description.

    Returns a :class:`ComponentType` other than ``request_type`` when the
    description clearly parses as that type's primary value AND carries no
    value token of ``request_type``'s own unit; otherwise ``None``.

    This backstops the cross-type gap behind #3590/#3597 (issue #4128):
    when a resistor-typed request (``330R``) is checked against a
    capacitor description (``"100nF ... Capacitor"``), the ohm extractor
    finds nothing -- previously read as "cannot validate, accept".  A
    description that unambiguously states *another* component's value is
    a different part, not an unvalidatable one, so it should reject.

    The rule is deliberately conservative to avoid false rejects on
    genuinely mixed-unit descriptions (RC networks, ferrite beads spec'd
    in Ω-at-MHz, etc.):

    - If the description matches ``request_type``'s own unit pattern, we
      do NOT report a foreign type -- the same-type extractor already
      handles it and any incidental foreign unit is not "dominant".
    - Only when exactly one foreign numeric type's unit pattern matches
      (and the request's own does not) is that type treated as dominant.
      An ambiguous description matching two foreign types resolves to
      ``None`` (cannot validate -- stay permissive).
    """
    if not description:
        return None

    request_pattern = _DESC_PATTERNS.get(request_type)
    if request_pattern is not None and request_pattern.search(description):
        # The description carries the request's own unit -- same-type
        # comparison applies; do not treat any co-occurring unit as a
        # dominating foreign type.
        return None

    foreign_types = [
        ctype
        for ctype, pattern in _DESC_PATTERNS.items()
        if ctype is not request_type and pattern.search(description)
    ]
    if len(foreign_types) != 1:
        # Zero foreign units -> genuinely cannot validate.
        # Multiple foreign units -> ambiguous; stay permissive.
        return None
    return foreign_types[0]


def find_value_mismatch(
    requested_value: str,
    reference: str,
    *,
    part_value: str = "",
    part_description: str = "",
    part_mfr: str = "",
) -> ValueMismatch | None:
    """Compare a BOM row's value against a candidate part's known value.

    Args:
        requested_value: The BOM row value (e.g. ``"16nF"``).
        reference: A reference designator from the row (e.g. ``"C10"``)
            used to determine the component type.
        part_value: The candidate part's parametric value field, if known.
        part_description: The candidate part's catalog description, used
            as a fallback when ``part_value`` is absent/unparseable.
        part_mfr: The candidate part's manufacturer part number, used as
            a last-resort fallback for capacitors (EIA code decoding).

    Returns:
        A :class:`ValueMismatch` when both sides parse numerically and
        clearly disagree, otherwise ``None`` (match OR cannot validate).
    """
    # Resolve the requested component type up front.  The type can be
    # known even when the numeric value is not (e.g. "330R" parses as a
    # RESISTOR with no SI value under the canonical parser) -- and the
    # cross-type reject in issue #4128 only needs the type, since values
    # of different types are not numerically comparable anyway.
    parsed_request = parse_component_value(requested_value, reference)
    if parsed_request.component_type not in _NUMERIC_TYPES:
        return None
    component_type = parsed_request.component_type
    requested_si: float | None = parsed_request.numeric_value

    candidate_si: float | None = None
    candidate_str = ""

    # Prefer the structured value field, parsed with the same parser
    # (and same reference hint) as the requested value.
    if part_value:
        parsed = parse_component_value(part_value, reference)
        if parsed.numeric_value is not None and parsed.component_type is component_type:
            candidate_si = parsed.numeric_value
            candidate_str = part_value

    # Fall back to scanning the catalog description.
    if candidate_si is None:
        extracted = _extract_from_description(part_description, component_type)
        if extracted is not None:
            candidate_si, candidate_str = extracted

    # Last resort for capacitors: decode the EIA code from the MPN
    # (covers sparse cache records that only carry the part number).
    if candidate_si is None and component_type is ComponentType.CAPACITOR:
        for text in (part_mfr, part_description):
            extracted = _extract_from_capacitor_mpn(text)
            if extracted is not None:
                candidate_si, candidate_str = extracted
                break

    if candidate_si is None:
        # No same-type value found.  Before accepting as "cannot
        # validate", check whether the description clearly states a
        # *different* component type's value (issue #4128: a 330R
        # resistor request validated against a "100nF ... Capacitor"
        # description).  A dominating foreign unit means the candidate is
        # a different part, so reject rather than accept.
        foreign_type = _description_dominant_type(part_description, component_type)
        if foreign_type is not None:
            foreign = _extract_from_description(part_description, foreign_type)
            candidate_str = foreign[1] if foreign is not None else foreign_type.value
            return ValueMismatch(
                requested_value=requested_value,
                candidate_value=candidate_str,
                requested_si=math.nan if requested_si is None else requested_si,
                candidate_si=math.nan,
            )
        return None  # cannot validate -- accept

    # We have a same-type candidate value.  A numeric comparison needs a
    # numeric request; if the request value did not parse numerically we
    # cannot compare magnitudes -- accept (same type, unvalidatable).
    if requested_si is None:
        return None

    if math.isclose(requested_si, candidate_si, rel_tol=VALUE_REL_TOLERANCE):
        return None

    return ValueMismatch(
        requested_value=requested_value,
        candidate_value=candidate_str,
        requested_si=requested_si,
        candidate_si=candidate_si,
    )


def is_wire_landing(footprint: str) -> bool:
    return footprint.split(":")[-1].casefold().startswith("solderwire")


_NUM = r"(?:\d+(?:\.\d*)?|\.\d+)"
_PERCENT = re.compile(rf"(?<![\w.])({_NUM})\s*%")
_WATTS = re.compile(rf"(?<![\w.])({_NUM})(?:\s*/\s*(\d+))?\s*(m?W)(?![a-z\d])", re.I)


def _watts(text: str) -> float | None:
    match = _WATTS.search(text)
    if match is None:
        return None
    divisor = int(match[2] or 1)
    if not divisor:
        return None
    return float(match[1]) / divisor * (0.001 if match[3].lower() == "mw" else 1)


def stated_ratings(item: BOMItem) -> tuple[re.Match[str] | None, float | None]:
    """Strictest tolerance match and power (W) the row states.

    Reads the Value field and the explicit ``Tolerance`` / ``Power`` /
    ``Wattage`` KiCad properties (case-insensitive), so ratings written
    either way constrain the assignment.
    """
    props = {k.casefold(): v for k, v in (getattr(item, "properties", None) or {}).items()}
    tol_texts = [item.value, props.get("tolerance", "")]
    pow_texts = [item.value, props.get("power", ""), props.get("wattage", "")]
    tolerances = [m for t in tol_texts if (m := _PERCENT.search(t or ""))]
    tolerance = min(tolerances, key=lambda m: float(m[1])) if tolerances else None
    powers = [w for t in pow_texts if (w := _watts(t or "")) is not None]
    return tolerance, (max(powers) if powers else None)


# Catalogue measurements that are not the initial tolerance / rated power.
_QUALIFIER = (
    r"(?:pulse|surge|peak|overload|load[\s-]*life|resistance\s+change|drift|stability"
    r"|temperature\s+coefficient|tcr)"
)
_QUALIFIED_PREFIX = re.compile(
    _QUALIFIER + r"(?:\s+(?:power|rating|resistance|change|of|is))*[\s:=±+/-]*$", re.I
)
_QUALIFIED_SUFFIX = re.compile(r"\s*[/(-]?\s*" + _QUALIFIER + r"\b", re.I)


def _is_rating(match: re.Match[str]) -> bool:
    text = match.string
    if re.match(r"\s*/\s*(?:[℃℉]|°\s*[CFK]|kelvin)", text[match.end() :], re.I):
        return False
    if _QUALIFIED_PREFIX.search(text[: match.start()]):
        return False
    suffix = _QUALIFIED_SUFFIX.match(text, match.end())
    if suffix is None:
        return True
    # A following qualifier can introduce a separate measurement ("1% pulse power 1 W").
    return bool(re.match(r"(?:\s+(?:power|rating|of))*[\s:=±+/-]*\d", text[suffix.end() :], re.I))


_RATED_POWER = re.compile(r"(?:rated\s+power|power\s+rating|rated)\s*[:=]?\s*", re.I)


def _candidate_tolerance(part: object) -> float | None:
    """Tolerance (percent) the catalogue record establishes, or None.

    The structured ``tolerance`` field wins; otherwise the description is used
    only when it states a single distinct percentage.
    """
    structured = _PERCENT.search(str(getattr(part, "tolerance", "") or ""))
    if structured:
        return float(structured[1])
    description = getattr(part, "description", "") or ""
    found = {float(m[1]) for m in _PERCENT.finditer(description) if _is_rating(m)}
    return found.pop() if len(found) == 1 else None


def _candidate_power(part: object) -> float | None:
    """Rated power (W) the catalogue record establishes, or None.

    Structured ``power_rating`` wins; then an explicit "rated power" phrase in
    the description (so "pulse power 1 W, rated power 125 mW" reads 125 mW);
    then a description with exactly one distinct wattage.
    """
    structured = _watts(str(getattr(part, "power_rating", "") or ""))
    if structured is not None:
        return structured
    description = getattr(part, "description", "") or ""
    for rated in _RATED_POWER.finditer(description):
        match = _WATTS.match(description, rated.end())
        if (
            match is not None
            and _is_rating(match)
            and not _QUALIFIED_PREFIX.search(description[: rated.start()])
        ):
            return _watts(match[0])
    values = {
        w for m in _WATTS.finditer(description) if (w := _watts(m[0])) is not None and _is_rating(m)
    }
    return values.pop() if len(values) == 1 else None


_MELF_SIZE = re.compile(r"MM[ABU]-?\d{4}(?!\d)", re.I)
_DIN_SIZE = re.compile(r"DIN[- ]?\d{4}(?!\d)", re.I)


def _body_problem(footprint: str, part: object) -> str | None:
    """Require the requested axial or MELF body, including a specified size."""
    if "axial" in footprint.casefold():
        family = re.compile(r"axial|DIN[- ]?\d{4}", re.I)
        pattern = _DIN_SIZE
        body = "axial"
    elif _NON_CHIP_BODY_RE.search(footprint):
        family = _NON_CHIP_BODY_RE
        pattern = _MELF_SIZE
        body = "MELF"
    else:
        return None

    package = getattr(part, "package", "") or ""
    texts = (
        [package]
        if package.strip()
        else [
            getattr(part, "description", "") or "",
            getattr(part, "mfr_part", "") or "",
        ]
    )
    if size := pattern.search(footprint):
        body = size[0]
        expected = re.sub(r"[- ]", "", body).upper()
        if any(
            re.sub(r"[- ]", "", m[0]).upper() == expected
            for t in texts
            for m in pattern.finditer(t)
        ):
            return None
    elif any(family.search(t) for t in texts):
        return None
    return f"catalogue does not establish the {body} body"


def sourcing_problem(item: BOMItem, part: SuggestedPart | Part | None) -> str | None:
    """Check specifications a broad nominal-value search can lose.

    For resistors a catalogue record must *positively* establish the chip
    package of a chip footprint and any stated tolerance / power rating; an
    unknown or undecodable record leaves the row unresolved.
    """
    mpn = getattr(item, "mpn", "")
    if mpn and (part is None or (part.mfr_part or "").casefold() != mpn.casefold()):
        return f"catalogue MPN does not match {mpn}"
    if not re.fullmatch(r"R\d+[A-Z]*", item.reference, re.I):
        return None
    requested = extract_package_from_footprint(item.footprint)
    if requested in CHIP_PACKAGES:
        structured = (getattr(part, "package", "") or "").strip()
        if structured and _PKG_FIELD_CHIP_RE.search(structured) is None:
            # A stated non-chip package is authoritative; never fall back to
            # decoding the MPN or description around it.
            return f"catalogue package {structured} is not the {requested} chip package"
        found_package = (
            _extract_part_chip_package(
                getattr(part, "package", "") or "",
                getattr(part, "description", "") or "",
                getattr(part, "mfr_part", "") or "",
                allow_mpn=True,
            )
            if part is not None
            else None
        )
        if found_package is None or found_package[0] != requested:
            return f"catalogue does not establish the {requested} package"
    body_problem = _body_problem(item.footprint, part)
    if body_problem:
        return body_problem
    tolerance, power = stated_ratings(item)
    props = {k.casefold(): v for k, v in (getattr(item, "properties", None) or {}).items()}
    if props.get("tolerance", "").strip() and tolerance is None:
        return "stated tolerance is not readable"
    if any(props.get(k, "").strip() for k in ("power", "wattage")) and power is None:
        return "stated power rating is not readable"
    if part is None and not (tolerance or power is not None):
        return None
    if tolerance:
        found = _candidate_tolerance(part)
        if found is None or found > float(tolerance[1]):
            return f"catalogue does not establish {tolerance[0]} resistor tolerance"
    if power is not None:
        found_power = _candidate_power(part)
        if found_power is None or found_power < power:
            return f"catalogue does not establish the required {power:g} W rating"
    return None


def check_lcsc_against_cache(
    cache: PartsCache | None,
    lcsc_part: str,
    requested_value: str,
    reference: str,
    *,
    footprint: str = "",
) -> LcscMismatch | None:
    """Validate an LCSC assignment against the local parts cache/DB.

    Looks the part up in the cache (ignoring expiry -- stale parametric
    data is still useful for detecting a 6x value disagreement) and
    compares its known value/description against the requested value.
    When ``footprint`` is provided, also compares the part's known chip
    package against the package extracted from the footprint (issue
    #3597: right value, wrong package -- C1525 0402 on 0805 pads).

    Returns:
        A :class:`ValueMismatch` or :class:`PackageMismatch` when the
        cache knows the part and it clearly disagrees; ``None`` when the
        part is unknown, both sides agree, or validation is not
        possible.
    """
    if cache is None or not lcsc_part:
        return None
    try:
        part = cache.get(lcsc_part, ignore_expiry=True)
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("Parts cache lookup failed for %s: %s", lcsc_part, e)
        return None
    if part is None:
        return None
    # No IC check here: enrichment (bom_enrich/bom_formats) relies on this
    # function's chip-only package policy (issue #7166).
    return _compare_part(part, requested_value, reference, footprint, None, check_ic=False)


# ---------------------------------------------------------------------------
# IC pin-count / package-family validation (issue #7166).
#
# Preflight-only.  ``find_package_mismatch`` above stays chip-only because
# BOM enrichment (``bom_enrich.py``) uses it to reject candidates; widening
# it would change which parts enrichment picks for fleet boards.
# ---------------------------------------------------------------------------

# Each regex below maps a whole family *group* to one key: naming differs
# between KiCad footprints and LCSC ``encapStandard`` strings (``TQFP-44``
# vs ``QFP-44(10x10)``, ``SOT-23-5`` vs ``SOT-25-5``, ``DIP-8`` vs
# ``PDIP-8``, ``HVSSOP-8`` vs ``MSOP-8-EP``), and members of a group
# compare as equivalent.  Group keys: SOT23, SOT223, SO, QFP, QFN, DIP.
_SOT223_RE = re.compile(r"^SOT-?223(?:-(\d+))?(?![0-9])")
# SOT-23 / SOT-25 / SOT-26 with optional -N and a trailing L (``SOT-23-6L``).
_SOT23_RE = re.compile(r"^SOT-?(23|25|26)(?![0-9])(?:-(\d+)L?)?(?![0-9])")
_SOT23_DEFAULT_PINS = {"23": 3, "25": 5, "26": 6}
_SO_RE = re.compile(
    r"^(HTSSOP|HVSSOP|VSSOP|TSSOP|MSOP|SSOP|SOIC|SOP|SO|TSOP(?:-?II)?)-?(\d+)(?![0-9])"
)
_QFP_RE = re.compile(r"^(HTQFP|LQFP|TQFP|QFP)-?(\d+)(?![0-9])")
_QFN_RE = re.compile(r"^([A-Z]{0,2}QFN|[A-Z]{0,2}DFN|LFCSP)-?(\d+)(?![0-9])")
_DIP_RE = re.compile(r"^(PDIP|SPDIP|DIP)-?(\d+)(?![0-9])")
_BGA_RE = re.compile(r"^(LFBGA|TFBGA|VFBGA|UFBGA|FBGA|BGA|LGA|WLCSP|CSP)-?(\d+)(?![0-9])")
# LCSC pin-count-first BGA form: ``48-TFBGA(6x8)`` (issue #8127).
_BGA_PINS_FIRST_RE = re.compile(
    r"^(\d+)-(LFBGA|TFBGA|VFBGA|UFBGA|FBGA|BGA|LGA|WLCSP|CSP)(?![A-Z0-9])"
)
# Body size: ``(10x10)`` on LCSC strings, ``_10x10mm`` on KiCad footprints.
_BODY_RE = re.compile(r"[(_-](\d+(?:\.\d+)?)X(\d+(?:\.\d+)?)(?:MM)?(?:\)|_|$|-)")
# Exposed pad / tab markers in a footprint name or part package string.
_EP_MARKER_RE = re.compile(r"(?<![A-Z])EP|POWERPAD|THERMAL|TAB")

BODY_TOLERANCE_MM = 0.25
PITCH_TOLERANCE_MM = 0.05

# Explicit pitch token in a KiCad footprint name (``..._P1.27mm``).
_PITCH_RE = re.compile(r"_P(\d+(?:\.\d+)?)MM")
# Lead pitch implied by the SO family name (issue #7180).  SSOP / TSOP are
# deliberately absent: their pitch varies (0.65/0.635/0.5 mm), so without an
# explicit ``_P`` token the pitch is unknown and never compared.
_SO_FAMILY_PITCH_MM = {
    "SOIC": 1.27,
    "SOP": 1.27,
    "SO": 1.27,
    "TSSOP": 0.65,
    "HTSSOP": 0.65,
    "MSOP": 0.65,
    "VSSOP": 0.65,
    "HVSSOP": 0.65,
}


# Pitches at or below this are the "fine" class (TSSOP/MSOP/VSSOP: 0.65 / 0.5 mm).
_FINE_PITCH_MAX_MM = 0.65 + PITCH_TOLERANCE_MM


def _pitches_conflict(a: IcPackage, b: IcPackage) -> bool:
    """True when two SO packages' lead pitches provably disagree.

    Two explicit ``_P`` tokens are compared exactly.  A family-name-derived
    pitch is only a class hint (LCSC strings such as ``MSOP-10`` never state
    pitch and real parts come in 0.5 mm as well as 0.65 mm), so then only the
    coarse (1.27 mm) vs fine (<= 0.65 mm) class is compared.
    """
    assert a.pitch is not None and b.pitch is not None
    if a.pitch_explicit and b.pitch_explicit:
        return abs(a.pitch - b.pitch) > PITCH_TOLERANCE_MM
    return (a.pitch <= _FINE_PITCH_MAX_MM) != (b.pitch <= _FINE_PITCH_MAX_MM)


@dataclass(frozen=True)
class IcPackage:
    """A recognized IC package: family, signal pin count, optional body."""

    family: str  # group key: SOT23 | SOT223 | SO | QFP | QFN | DIP | BGA
    pins: int
    body: tuple[float, float] | None = None
    exposed_pad: bool = False
    pitch: float | None = None  # lead pitch in mm; SO group only, None = unknown
    pitch_explicit: bool = False  # True when read from a ``_P`` token, not the family name


def parse_ic_package(text: str) -> IcPackage | None:
    """Parse an IC package family and pin count from a package/footprint name.

    Accepts LCSC ``encapStandard`` strings (``SOT-25-5``, ``QFP-44(10x10)``,
    ``HTSSOP-28``, ``MSOP-8-EP``, ``TSOP-54-10.2mm``, ``PDIP-8``) and KiCad
    footprint names with or without the library prefix
    (``Package_SO:SOIC-8_3.9x4.9mm_P1.27mm``, ``SOT-223-3_TabPin2``).

    Returns ``None`` for anything that is not a recognized IC family
    (connectors, switches, crystals, chip passives, ``SMD-4P``...), which
    callers treat as "cannot validate".
    """
    if not text:
        return None
    name = text.rsplit(":", 1)[-1].strip().upper().replace(" ", "")
    if not name:
        return None
    exposed = bool(_EP_MARKER_RE.search(name))

    m = _BGA_PINS_FIRST_RE.match(name)
    if m is not None:
        name = f"{m.group(2)}-{m.group(1)}{name[m.end() :]}"

    m = _SOT223_RE.match(name)
    if m is not None:
        pins = int(m.group(1)) if m.group(1) else 3
        return IcPackage("SOT223", pins, None, True)  # the tab is an extra pad

    m = _SOT23_RE.match(name)
    if m is not None:
        pins = int(m.group(2)) if m.group(2) else _SOT23_DEFAULT_PINS[m.group(1)]
        return IcPackage("SOT23", pins, None, exposed)

    m = _SO_RE.match(name)
    if m is not None:
        family = m.group(1)
        pitch_m = _PITCH_RE.search(name, m.end())
        pitch = float(pitch_m.group(1)) if pitch_m else _SO_FAMILY_PITCH_MM.get(family)
        return IcPackage(
            "SO",
            int(m.group(2)),
            None,
            exposed or family in ("HTSSOP", "HVSSOP"),
            pitch,
            pitch_m is not None,
        )

    for regex, family in ((_QFP_RE, "QFP"), (_QFN_RE, "QFN")):
        m = regex.match(name)
        if m is not None:
            body_m = _BODY_RE.search(name, m.end())
            body = (float(body_m.group(1)), float(body_m.group(2))) if body_m else None
            return IcPackage(family, int(m.group(2)), body, exposed or family == "QFN")

    m = _DIP_RE.match(name)
    if m is not None:
        return IcPackage("DIP", int(m.group(2)), None, exposed)

    m = _BGA_RE.match(name)
    if m is not None:
        return IcPackage("BGA", int(m.group(2)), None, False)

    return None


def _numeric_pad_count(pad_numbers: Iterable[str]) -> int:
    """Count distinct numeric pad numbers.

    Drops ``MP`` mounting pads, unnumbered paste/thermal-via pads and
    duplicates (a SOT-223 tab numbered ``2`` like pin 2).
    """
    return len({str(n).strip() for n in pad_numbers if str(n).strip().isdigit()})


def find_ic_package_mismatch(
    footprint_name: str,
    pad_numbers: Iterable[str] | None,
    part_package: str,
) -> PackageMismatch | None:
    """Compare an IC part's package family/pin count with its footprint.

    Preflight-only companion of :func:`find_package_mismatch` (issue #7166).

    - The part side must parse to a recognized IC family
      (:func:`parse_ic_package`); otherwise the check cannot validate and
      accepts.
    - When ``pad_numbers`` are known (the PCB footprint's pads), the part's
      pin count must equal the number of distinct numeric pads, or that
      count minus one when the extra pad is an exposed pad / tab (marked in
      the footprint name or implied by the part package).
    - When the footprint name also parses, the families must belong to the
      same group, the pin counts must agree (if no pads were supplied), SO
      lead pitches must not conflict when both are known (SOIC 1.27 mm vs
      TSSOP/MSOP -- issue #7180; a pitch implied only by the family name
      is compared as coarse vs fine class, never 0.65 vs 0.5 mm), and QFP/QFN bodies must agree within :data:`BODY_TOLERANCE_MM` when both
      sides state one.

    Returns:
        A :class:`PackageMismatch` describing the disagreement, or ``None``
        (match OR cannot validate).
    """
    part = parse_ic_package(part_package)
    if part is None:
        return None
    footprint = parse_ic_package(footprint_name)
    fp_label = footprint_name.rsplit(":", 1)[-1] if footprint_name else "(unnamed footprint)"

    def mismatch(source: str) -> PackageMismatch:
        return PackageMismatch(
            requested_package=fp_label,
            candidate_package=part_package,
            candidate_source=source,
        )

    if footprint is not None and footprint.family != part.family:
        return mismatch(f"package family {part.family} vs footprint family {footprint.family}")

    if pad_numbers is not None:
        count = _numeric_pad_count(pad_numbers)
        if count:
            # The footprint name may mark an EP even when its family is
            # unparseable (``TI_PWP0028C_EP3.4x9.7..._ThermalVias``).
            exposed = part.exposed_pad or bool(_EP_MARKER_RE.search(fp_label.upper()))
            if part.pins != count and not (exposed and part.pins == count - 1):
                return mismatch(f"pin count {part.pins} vs {count} footprint pads")
    elif footprint is not None and footprint.pins != part.pins:
        return mismatch(f"pin count {part.pins} vs footprint {footprint.pins}")

    if (
        footprint is not None
        and part.family == "SO"
        and part.pitch is not None
        and footprint.pitch is not None
        and _pitches_conflict(part, footprint)
    ):
        return mismatch(f"pitch {part.pitch:g}mm vs footprint {footprint.pitch:g}mm")

    if (
        footprint is not None
        and part.family in ("QFP", "QFN")
        and part.body is not None
        and footprint.body is not None
    ):
        if any(
            abs(a - b) > BODY_TOLERANCE_MM for a, b in zip(part.body, footprint.body, strict=True)
        ):
            return mismatch(
                f"body {part.body[0]:g}x{part.body[1]:g}mm vs footprint "
                f"{footprint.body[0]:g}x{footprint.body[1]:g}mm"
            )
    return None


# ---------------------------------------------------------------------------
# Pin-header row x pin count (issue #7446).
# ---------------------------------------------------------------------------

_HEADER_FP_RE = re.compile(r"PIN(?:HEADER|SOCKET)_(\d+)X(\d+)")
# ``NxM`` / ``N*M`` / ``NxMP`` -- never a pitch/dimension (``2.54mm``, ``5.84mm``).
_HEADER_SHAPE_RE = re.compile(r"(?<![\d.])(\d+)\s*[xX*]\s*(\d+)P?(?![\d.]|\s*mm)")
# Single-token total pin count in an MPN: ``PZ254V-11-08P`` (not ``-2PZZ``).
_HEADER_MPN_COUNT_RE = re.compile(r"-(\d{1,3})P(?![A-Za-z0-9])")
# Total pin count in description prose: ``Pin Header 2 Position``,
# ``Connector Header 5 position``, ``8 Pin``, ``8-pin``.  The ``(?<![\d.])``
# guard keeps pitch digits (``2.54``) from being read as a count.
_HEADER_PROSE_COUNT_RE = re.compile(
    r"(?<![\d.])(\d{1,3})\s*-?\s*(?:positions?|pins?)(?![A-Za-z])", re.IGNORECASE
)


def _stated_header_counts(
    part_description: str, part_mfr: str
) -> tuple[set[int], set[tuple[int, int]]]:
    """Every pin count and ``NxM`` shape an LCSC record states, in any form.

    Collects all ``NxM`` / ``N*M`` shapes (description and MPN), every
    ``-NNP`` MPN suffix, and every ``N Position`` / ``N Pin`` / ``N-pin``
    description phrase.  Returns ``(totals, shapes)``; shapes are stored
    sorted, so ``1x8`` and ``8x1`` are the same shape.
    """
    totals: set[int] = set()
    shapes: set[tuple[int, int]] = set()
    for text in (part_description, part_mfr):
        for m in _HEADER_SHAPE_RE.finditer(text or ""):
            rows, cols = int(m.group(1)), int(m.group(2))
            if rows and cols:
                totals.add(rows * cols)
                shapes.add((min(rows, cols), max(rows, cols)))
    totals.update(int(n) for n in _HEADER_MPN_COUNT_RE.findall(part_mfr or ""))
    totals.update(int(n) for n in _HEADER_PROSE_COUNT_RE.findall(part_description or ""))
    totals.discard(0)
    return totals, shapes


def _part_header_count(
    part_description: str, part_mfr: str
) -> tuple[int, tuple[int, int] | None] | None:
    """Return ``(total pins, (rows, cols) or None)`` stated by an LCSC record.

    Every form the record states is collected (:func:`_stated_header_counts`):
    an ``NxM`` shape (description or MPN), a ``-NNP`` MPN suffix, and
    ``N Position`` / ``N Pin`` / ``N-pin`` description prose.  The last two
    give a total only, with no shape, so ``PZ254V-12-08P`` (2x4) on a
    ``1x08`` footprint passes on total; a ``2x4P`` in the description would
    still catch it.  A record whose forms disagree -- two different totals
    (``1x3 header 2 Pin``, or an MPN ``-02P`` against ``8 Pin`` prose) or
    two different shapes with the same total -- is ambiguous and yields
    ``None`` (issue #7446): no form may silently win over another.
    """
    totals, shapes = _stated_header_counts(part_description, part_mfr)
    if len(totals) != 1 or len(shapes) > 1:
        return None
    return totals.pop(), (shapes.pop() if shapes else None)


def _header_footprint_label(footprint_name: str) -> str | None:
    """The ``PinHeader_RxC`` / ``PinSocket_RxC`` footprint label, else ``None``."""
    fp_label = footprint_name.rsplit(":", 1)[-1] if footprint_name else ""
    return fp_label if _HEADER_FP_RE.search(fp_label.upper()) else None


def header_pin_count_problem(
    footprint_name: str, part_description: str = "", part_mfr: str = ""
) -> str | None:
    """Why a header/socket footprint's part cannot be pin-checked, else ``None``.

    :data:`UNVERIFIED_HEADER_CONFLICT` when the record states pin counts or
    shapes that disagree with each other, :data:`UNVERIFIED_HEADER_COUNT`
    when it states none.  ``None`` for a non-header footprint or a record
    with one consistent count.
    """
    if _header_footprint_label(footprint_name) is None:
        return None
    if _part_header_count(part_description, part_mfr) is not None:
        return None
    totals, shapes = _stated_header_counts(part_description, part_mfr)
    if len(totals) > 1 or len(shapes) > 1:
        return UNVERIFIED_HEADER_CONFLICT
    return UNVERIFIED_HEADER_COUNT


def header_pin_count_unreadable(
    footprint_name: str, part_description: str = "", part_mfr: str = ""
) -> bool:
    """True when a header/socket footprint's part states no usable pin count.

    :func:`find_header_pin_mismatch` returns ``None`` both for "counts agree"
    and for "cannot read a count"; this tells the two apart so callers can
    report the latter as ``unverified`` rather than ``match`` (issue #7446).
    A record stating conflicting counts is unreadable too.
    """
    return header_pin_count_problem(footprint_name, part_description, part_mfr) is not None


def find_header_pin_mismatch(
    footprint_name: str,
    pad_numbers: Iterable[str] | None,
    part_package: str,
    part_description: str = "",
    part_mfr: str = "",
) -> PackageMismatch | None:
    """Compare a pin header/socket's stated pin count with its footprint.

    Preflight-only companion of :func:`find_ic_package_mismatch` (issue
    #7446): the IC guard ignores connectors, so a 1x2 header on a
    ``PinHeader_1x08`` footprint passed on pitch alone.

    The footprint must be named ``PinHeader_RxC`` / ``PinSocket_RxC`` and the
    part must state a count (``NxM`` in the description/MPN, a ``-NNP`` MPN
    suffix meaning total pins, or ``N Position`` / ``N Pin`` prose -- see
    :func:`_part_header_count`).  A mismatch is a different total, a different
    ``NxM`` shape, or a numeric pad count that differs from the part's total.
    Anything unparseable returns ``None`` (cannot validate); use
    :func:`header_pin_count_unreadable` to tell that apart from agreement.
    """
    fp_label = footprint_name.rsplit(":", 1)[-1] if footprint_name else ""
    fm = _HEADER_FP_RE.search(fp_label.upper())
    if fm is None:
        return None
    stated = _part_header_count(part_description, part_mfr)
    if stated is None:
        return None
    total, shape = stated
    fp_rows, fp_cols = int(fm.group(1)), int(fm.group(2))

    def mismatch(source: str) -> PackageMismatch:
        return PackageMismatch(
            requested_package=fp_label,
            candidate_package=part_package,
            candidate_source=source,
        )

    if total != fp_rows * fp_cols or (
        shape is not None and shape != (min(fp_rows, fp_cols), max(fp_rows, fp_cols))
    ):
        label = f"{shape[0]}x{shape[1]}" if shape else str(total)
        return mismatch(f"pin count {label} vs footprint {fp_rows}x{fp_cols:02d}")
    if pad_numbers is not None:
        count = _numeric_pad_count(pad_numbers)
        if count and count != total:
            return mismatch(f"pin count {total} vs {count} footprint pads")
    return None


# ---------------------------------------------------------------------------
# Tri-state assignment verdict (issue #7166).
# ---------------------------------------------------------------------------

VerdictStatus = Literal["match", "mismatch", "unverified"]


@dataclass(frozen=True)
class LookupProvenance:
    """What each local source did for one assignment (issue #10386).

    ``hit`` / ``miss``: the source was searched.  ``missing`` / ``unreadable``:
    the offline catalog file was absent or could not be queried, so nothing
    follows about the part.  ``not_consulted``: it was not needed (a cache
    record stating a package) or no reader was given.
    """

    cache: str = "not_consulted"  # hit | miss | unreadable | not_consulted
    catalog: str = "not_consulted"  # hit | miss | missing | unreadable | not_consulted


@dataclass(frozen=True)
class LcscVerdict:
    """Outcome of validating one LCSC assignment.

    ``match``: the part is known (parts cache or offline catalog) and nothing
    we can compare disagrees.  ``mismatch``: a known part clearly disagrees
    (``mismatch`` set).  ``unverified``: the check that matters could not be
    run -- distinct from ``match``.  ``reason`` says why: the part is in
    neither source (:data:`UNVERIFIED_NOT_FOUND`, ``source`` is ``None``), or
    it is known but sits on a pin header/socket footprint and states no
    readable pin count (:data:`UNVERIFIED_HEADER_COUNT`, issue #7446), so a
    2-pin part on an 8-pin header cannot be ruled out.
    """

    status: VerdictStatus
    source: str | None = None  # "parts cache" | "offline catalog"
    mismatch: LcscMismatch | None = None
    reason: str | None = None
    #: The resolved record the verdict was computed from, so callers (the
    #: ``bom_lcsc_stock`` check, issue #8121) need no second lookup.
    part: Part | None = None
    #: Where the lookups reached, so ``unverified`` can be attributed to the
    #: sources instead of read as a fact about the part.
    lookups: LookupProvenance = LookupProvenance()


@dataclass(frozen=True)
class StockShortfall:
    """A part whose recorded stock cannot cover the purchasable quantity."""

    needed: int
    available: int
    verified: bool  # live observation within 24h (``Part.stock_verified``)
    source: str  # ``Part.stock_source``: "live" | "cache" | "unknown" | ...
    observed_at: datetime | None = None

    def describe(self) -> str:
        if self.verified:
            when = "live"
        else:
            age = ""
            if self.observed_at is not None:
                now = datetime.now(tz=self.observed_at.tzinfo)
                age = f", {max(0, (now - self.observed_at).days)}d old"
            when = f"unverified {self.source}{age}"
        return f"needs {self.needed}, stock {self.available} ({when})"


def stock_shortfall(part: Part, qty_per_board: int, boards: int) -> StockShortfall | None:
    """Return a shortfall if stock falls below fitted demand or the catalog minimum.

    Stock exactly equal to the required order quantity is sufficient.
    """
    if qty_per_board <= 0:
        return None
    needed = max(qty_per_board * max(1, boards), part.min_order)
    if part.stock >= needed:
        return None
    return StockShortfall(
        needed=needed,
        available=part.stock,
        verified=part.stock_verified,
        source=part.stock_source,
        observed_at=part.fetched_at,
    )


UNVERIFIED_NOT_FOUND = "not in parts cache or offline catalog"
UNVERIFIED_HEADER_COUNT = "pin count not stated by part"
UNVERIFIED_HEADER_CONFLICT = "conflicting pin counts stated by part"
#: Reasons meaning "known header/socket part, pin count not verifiable".
#: Deterministic facts about the part record (not the cache), so
#: ``--strict-preflight`` fails on them (issue #7446).
UNVERIFIED_HEADER_REASONS = frozenset({UNVERIFIED_HEADER_COUNT, UNVERIFIED_HEADER_CONFLICT})


#: KiCad footprint library prefix -> discrete component class (issue #8113).
_DISCRETE_FOOTPRINT_LIBS = {
    "DIODE_SMD": "diode",
    "DIODE_THT": "diode",
    "RESISTOR_SMD": "resistor",
    "RESISTOR_THT": "resistor",
    "CAPACITOR_SMD": "capacitor",
    "CAPACITOR_THT": "capacitor",
    "INDUCTOR_SMD": "inductor",
    "INDUCTOR_THT": "inductor",
    "LED_SMD": "led",
    "LED_THT": "led",
}
#: IC families that never belong on a discrete footprint.  SOT-23/223 are
#: excluded: diodes and transistors legitimately ship in them.
_IC_ONLY_FAMILIES = frozenset({"BGA", "QFP", "QFN", "SO", "DIP"})
#: ``DIP-<pins>`` token inside a KiCad footprint label.  ``Diode_THT`` ships
#: ``Diode_Bridge_DIP-4_*``, which ``parse_ic_package`` cannot see (prefix
#: match), so a DIP bridge rectifier is matched by pin count here (issue #8132).
_FOOTPRINT_DIP_RE = re.compile(r"(?<![A-Z0-9])DIP-?(\d+)(?![0-9])")
#: LCSC IC category / subcategory text found in part descriptions.  Generic
#: words are only listed in their LCSC phrase form ("Logic Gates", not bare
#: "Logic"): a diode "for logic lines" or a "memory backup" cap is not an IC
#: (issue #8124).  Phrases taken from the offline jlcparts catalog.
_IC_CATEGORY_TEXT = (
    "MICROCONTROLLERS",
    "EMBEDDED PROCESSORS",
    "INTERFACE ICS",
    "POWER MANAGEMENT ICS",
    "AMPLIFIERS",
    "CLOCK/TIMING",
    "DATA CONVERTERS",
    "LOGIC ICS",
    "LOGIC GATES",
    "SPECIALTY LOGIC",
    "PROGRAMMABLE LOGIC DEVICE",
    "MEMORY ICS",
    "NON-VOLATILE MEMORY",
    "RANDOM ACCESS MEMORY",
    "FIFOS MEMORY",
    "MEMORY CONTROLLERS",
    "MEMORY - CONFIGURATION PROMS",
    "MEMORY - SERIAL MCP",
)
#: Whole-word match: a token never matches inside another word.
_IC_CATEGORY_RE = re.compile(
    r"(?<![A-Z0-9])(" + "|".join(re.escape(t) for t in _IC_CATEGORY_TEXT) + r")(?![A-Z0-9])"
)


def find_discrete_footprint_ic_mismatch(
    footprint_name: str,
    part_package: str,
    part_description: str,
) -> PackageMismatch | None:
    """Flag an IC part assigned to a discrete (diode/R/C/L/LED) footprint.

    Works without PCB pads (schematic-only BOMs).  Reads the IC category from
    the description, not ``Part.category`` (which mis-files "Power-on reset").
    """
    if not footprint_name or ":" not in footprint_name:
        return None
    lib = footprint_name.split(":", 1)[0].strip().upper()
    cls = _DISCRETE_FOOTPRINT_LIBS.get(lib)
    if cls is None:
        return None
    fp_label = footprint_name.rsplit(":", 1)[-1]
    pkg = parse_ic_package(part_package)
    if pkg is not None and pkg.family in _IC_ONLY_FAMILIES:
        if pkg.family == "DIP":
            dip_m = _FOOTPRINT_DIP_RE.search(fp_label.upper())
            if dip_m is not None and int(dip_m.group(1)) == pkg.pins:
                return None
        reason = f"IC package {part_package} on discrete {cls} footprint {footprint_name}"
    else:
        desc = (part_description or "").upper()
        found = _IC_CATEGORY_RE.search(desc)
        if found is None:
            return None
        hit = found.group(1)
        reason = f"IC category '{hit.title()}' on discrete {cls} footprint {footprint_name}"
    return PackageMismatch(
        requested_package=fp_label,
        candidate_package=part_package,
        candidate_source=reason,
    )


def _compare_part(
    part: Part,
    requested_value: str,
    reference: str,
    footprint: str,
    pad_numbers: Iterable[str] | None,
    *,
    check_ic: bool,
) -> LcscMismatch | None:
    mismatch: LcscMismatch | None = find_value_mismatch(
        requested_value,
        reference,
        part_value=part.value,
        part_description=part.description,
        part_mfr=part.mfr_part,
    )
    if mismatch is None and footprint:
        mismatch = find_package_mismatch(
            footprint,
            reference,
            part_package=part.package,
            part_description=part.description,
            part_mfr=part.mfr_part,
        )
    if mismatch is None and check_ic and (footprint or pad_numbers is not None):
        mismatch = find_ic_package_mismatch(footprint, pad_numbers, part.package)
        if mismatch is None:
            mismatch = find_discrete_footprint_ic_mismatch(
                footprint, part.package, part.description
            )
        if mismatch is None:
            mismatch = find_header_pin_mismatch(
                footprint, pad_numbers, part.package, part.description, part.mfr_part
            )
    return mismatch


def verify_lcsc_assignment(
    cache: PartsCache | None,
    catalog: JlcpartsCatalog | None,
    lcsc_part: str,
    requested_value: str,
    reference: str,
    *,
    footprint: str = "",
    pad_numbers: Iterable[str] | None = None,
) -> LcscVerdict:
    """Validate an LCSC assignment, distinguishing "unknown" from "agrees".

    Read-only: looks the part up in the parts cache (ignoring expiry), then
    in the offline jlcparts catalog when the cache misses or its record has
    no ``package``.  Never writes to the cache and never touches the
    network.  Besides the value and chip-package checks of
    :func:`check_lcsc_against_cache`, runs :func:`find_ic_package_mismatch`.
    ``lookups`` records what each source did, so a part no source resolved
    can be attributed to the sources (issue #10386).
    """
    if not lcsc_part:
        return LcscVerdict("unverified", reason=UNVERIFIED_NOT_FOUND)

    candidates: list[tuple[Part, str]] = []
    cache_state = "not_consulted"
    if cache is not None:
        cache_state = "miss"
        try:
            cached = cache.get(lcsc_part, ignore_expiry=True)
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("Parts cache lookup failed for %s: %s", lcsc_part, e)
            cached = None
            cache_state = "unreadable"
        if cached is not None:
            candidates.append((cached, "parts cache"))
            cache_state = "hit"
    catalog_state = "not_consulted"
    if catalog is not None and (not candidates or not candidates[0][0].package):
        listed: Part | None = None
        try:
            found = catalog.lookup_with_status(lcsc_part)
            listed, catalog_state = found.part, found.status
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("Offline catalog lookup failed for %s: %s", lcsc_part, e)
            catalog_state = "unreadable"
        if listed is not None:
            candidates.append((listed, "offline catalog"))
    lookups = LookupProvenance(cache_state, catalog_state)

    if not candidates:
        return LcscVerdict("unverified", reason=UNVERIFIED_NOT_FOUND, lookups=lookups)

    # Stock comes from the most trustworthy record: a live-verified one, else
    # the first that states a provenance, else the first (issue #8121).
    stock_part = next(
        (p for p, _ in candidates if p.stock_verified),
        next((p for p, _ in candidates if p.stock_source != "unknown"), candidates[0][0]),
    )
    for part, source in candidates:
        mismatch = _compare_part(
            part, requested_value, reference, footprint, pad_numbers, check_ic=True
        )
        if mismatch is not None:
            return LcscVerdict("mismatch", source, mismatch, part=stock_part, lookups=lookups)
    # A header/socket footprint whose part states no readable pin count was
    # never pin-checked: report it, never a bare ``match`` (issue #7446).
    problems = [
        header_pin_count_problem(footprint, part.description, part.mfr_part)
        for part, _ in candidates
    ]
    if all(problems):
        return LcscVerdict(
            "unverified",
            candidates[-1][1],
            reason=problems[-1],
            part=stock_part,
            lookups=lookups,
        )
    return LcscVerdict("match", candidates[-1][1], part=stock_part, lookups=lookups)


# ---------------------------------------------------------------------------
# Manufacturer and datasheet conflict review (Issue #11477)
# ---------------------------------------------------------------------------

MakerConflictKind = Literal["manufacturer_mismatch", "datasheet_maker_mismatch"]

# Strip parenthetical annotations such as LCSC's bilingual names
# ("MORNSUN(金升阳)") or regional qualifiers ("Espressif Systems (Shanghai)")
# when non-empty text remains outside the parentheses.
_PAREN_SEGMENT_RE = re.compile(r"[(（][^()（）]*[)）]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Single-token trailing legal/corporate suffixes stripped during normalisation.
_LEGAL_SUFFIXES = frozenset(
    {
        "ab",
        "ag",
        "bv",
        "co",
        "company",
        "corp",
        "corporation",
        "enterprises",
        "gmbh",
        "group",
        "holdings",
        "inc",
        "incorporated",
        "kg",
        "kk",
        "limited",
        "llc",
        "llp",
        "lp",
        "ltd",
        "nv",
        "oy",
        "plc",
        "pte",
        "pty",
        "sa",
        "sarl",
        "sas",
        "se",
        "spa",
        "srl",
    }
)

# Two-token trailing legal suffixes (e.g. "N.V.", "S.A.", "Sdn. Bhd.").
_LEGAL_SUFFIX_PAIRS = frozenset(
    {
        ("a", "s"),
        ("b", "v"),
        ("k", "k"),
        ("n", "v"),
        ("s", "a"),
        ("sdn", "bhd"),
    }
)

# Exact normalized-name aliases -> canonical maker key.
_MANUFACTURER_ALIASES: dict[str, str] = {
    "adi": "analog devices",
    "allegro": "allegro microsystems",
    "bosch sensortec": "bosch",
    "cjt": "changjiang connectors",
    "diodes": "diodes",
    "espressif": "espressif",
    "espressif systems": "espressif",
    "fh": "fenghua",
    "fenghua advanced technology": "fenghua",
    "ftdi": "ftdi",
    "future technology devices international": "ftdi",
    "gigadevice": "gigadevice",
    "gigadevice semiconductor": "gigadevice",
    "holtek": "holtek",
    "holtek semiconductor": "holtek",
    "infineon": "infineon",
    "infineon technologies": "infineon",
    "lite on": "lite on",
    "liteon": "lite on",
    "mean well": "mean well",
    "meanwell": "mean well",
    "microchip": "microchip",
    "microchip technology": "microchip",
    "monolithic power": "monolithic power systems",
    "monolithic power systems": "monolithic power systems",
    "mornsun": "mornsun",
    "mornsun power": "mornsun",
    "mps": "monolithic power systems",
    "murata": "murata",
    "murata electronics": "murata",
    "murata manufacturing": "murata",
    "nanjing qinheng microelectronics": "wch",
    "nordic": "nordic semiconductor",
    "nordic semiconductor": "nordic semiconductor",
    "nxp": "nxp",
    "nxp semiconductors": "nxp",
    "omron": "omron",
    "omron electronic components": "omron",
    "omron electronics": "omron",
    "on semiconductor": "onsemi",
    "onsemi": "onsemi",
    "panasonic": "panasonic",
    "panasonic electronic components": "panasonic",
    "panasonic industry": "panasonic",
    "realtek": "realtek",
    "realtek semiconductor": "realtek",
    "recom": "recom",
    "recom power": "recom",
    "renesas": "renesas",
    "renesas electronics": "renesas",
    "rohm": "rohm",
    "rohm semiconductor": "rohm",
    "samsung": "samsung",
    "samsung electro mechanics": "samsung",
    "seiko epson": "epson",
    "semco": "samsung",
    "silabs": "silicon labs",
    "silicon laboratories": "silicon labs",
    "silicon labs": "silicon labs",
    "skyworks": "skyworks",
    "skyworks solutions": "skyworks",
    "st": "stmicroelectronics",
    "st microelectronics": "stmicroelectronics",
    "stm": "stmicroelectronics",
    "stmicroelectronics": "stmicroelectronics",
    "sunlord": "sunlord",
    "te": "te connectivity",
    "te connectivity": "te connectivity",
    "texas instruments": "texas instruments",
    "ti": "texas instruments",
    "toshiba": "toshiba",
    "toshiba electronic devices storage": "toshiba",
    "traco": "traco power",
    "traco electronic": "traco power",
    "traco power": "traco power",
    "uni ohm": "uni royal",
    "uni royal": "uni royal",
    "uniroyal": "uni royal",
    "vishay": "vishay",
    "vishay intertechnology": "vishay",
    "wch": "wch",
    "winchiphead": "wch",
    "wuerth elektronik": "wurth elektronik",
    "wurth": "wurth elektronik",
    "wurth elektronik": "wurth elektronik",
    "xp power": "xp power",
    "yageo": "yageo",
    "ylptec": "ylptec",
}

# Distinctive brand prefixes where a longer corporate name starting with the
# brand (e.g. "Mornsun Guangzhou Science & Technology") identifies the same
# maker.  Generic words ("analog", "national", "texas", "silicon", "power",
# "china", "shenzhen", ...) are intentionally excluded.
_BRAND_PREFIX_ALIASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("allegro", "microsystems"), "allegro microsystems"),
    (("analog", "devices"), "analog devices"),
    (("mean", "well"), "mean well"),
    (("monolithic", "power"), "monolithic power systems"),
    (("nordic", "semiconductor"), "nordic semiconductor"),
    (("samsung", "electro"), "samsung"),
    (("silicon", "labs"), "silicon labs"),
    (("taiyo", "yuden"), "taiyo yuden"),
    (("te", "connectivity"), "te connectivity"),
    (("texas", "instruments"), "texas instruments"),
    (("wurth", "elektronik"), "wurth elektronik"),
    (("wuerth", "elektronik"), "wurth elektronik"),
    (("xp", "power"), "xp power"),
    (("abracon",), "abracon"),
    (("amphenol",), "amphenol"),
    (("bourns",), "bourns"),
    (("coilcraft",), "coilcraft"),
    (("diodes",), "diodes"),
    (("espressif",), "espressif"),
    (("gigadevice",), "gigadevice"),
    (("holtek",), "holtek"),
    (("infineon",), "infineon"),
    (("kemet",), "kemet"),
    (("littelfuse",), "littelfuse"),
    (("melexis",), "melexis"),
    (("microchip",), "microchip"),
    (("molex",), "molex"),
    (("mornsun",), "mornsun"),
    (("murata",), "murata"),
    (("nexperia",), "nexperia"),
    (("nxp",), "nxp"),
    (("omron",), "omron"),
    (("onsemi",), "onsemi"),
    (("panasonic",), "panasonic"),
    (("recom",), "recom"),
    (("renesas",), "renesas"),
    (("rohm",), "rohm"),
    (("sensirion",), "sensirion"),
    (("stmicroelectronics",), "stmicroelectronics"),
    (("sunlord",), "sunlord"),
    (("toshiba",), "toshiba"),
    (("traco",), "traco power"),
    (("vishay",), "vishay"),
    (("yageo",), "yageo"),
    (("ylptec",), "ylptec"),
)

# Manufacturer-owned datasheet domains -> display name.
#
# Only domains owned by a single component manufacturer belong here.
# Distributor mirrors (lcsc.com, digikey.com, mouser.com, farnell.com,
# octopart.com, rs-online.com, ...) and generic hosts are intentionally
# absent so links to distributor-hosted PDFs stay quiet.
_DATASHEET_HOST_TO_MAKER: dict[str, str] = {
    # Power modules & converters (motivating issue #11477)
    "mornsun-power.com": "Mornsun",
    "mornsun.cn": "Mornsun",
    "recom-power.com": "RECOM",
    "tracopower.com": "Traco Power",
    "meanwell.com": "MEAN WELL",
    "xppower.com": "XP Power",
    "cui.com": "CUI",
    "sameskydevices.com": "Same Sky",
    "ylptec.com": "YLPTEC",
    # Major semiconductor manufacturers
    "ti.com": "Texas Instruments",
    "st.com": "STMicroelectronics",
    "analog.com": "Analog Devices",
    "microchip.com": "Microchip",
    "nxp.com": "NXP",
    "infineon.com": "Infineon",
    "onsemi.com": "onsemi",
    "diodes.com": "Diodes Incorporated",
    "nexperia.com": "Nexperia",
    "rohm.com": "ROHM",
    "espressif.com": "Espressif",
    "renesas.com": "Renesas",
    "toshiba.semicon-storage.com": "Toshiba",
    "nordicsemi.com": "Nordic Semiconductor",
    "silabs.com": "Silicon Labs",
    "monolithicpower.com": "Monolithic Power Systems",
    "allegromicro.com": "Allegro MicroSystems",
    "melexis.com": "Melexis",
    "sensirion.com": "Sensirion",
    "bosch-sensortec.com": "Bosch",
    "ftdichip.com": "FTDI",
    "skyworksinc.com": "Skyworks",
    "qorvo.com": "Qorvo",
    "wolfspeed.com": "Wolfspeed",
    "holtek.com": "Holtek",
    "gigadevice.com": "GigaDevice",
    "wch-ic.com": "WCH",
    "wch.cn": "WCH",
    # Passives, magnetics, protection, connectors
    "vishay.com": "Vishay",
    "murata.com": "Murata",
    "yageo.com": "YAGEO",
    "kemet.com": "KEMET",
    "samsungsem.com": "Samsung",
    "yuden.co.jp": "Taiyo Yuden",
    "we-online.com": "Wurth Elektronik",
    "bourns.com": "Bourns",
    "littelfuse.com": "Littelfuse",
    "coilcraft.com": "Coilcraft",
    "panasonic.com": "Panasonic",
    "te.com": "TE Connectivity",
    "molex.com": "Molex",
    "amphenol.com": "Amphenol",
    "jst-mfg.com": "JST",
    "jst.com": "JST",
    "omron.com": "Omron",
    "abracon.com": "Abracon",
    "sitime.com": "SiTime",
    "sunlordinc.com": "Sunlord",
}


def _clean_field(value: str) -> str:
    """Strip whitespace and treat KiCad's ``~`` placeholder as empty."""
    cleaned = (value or "").strip()
    return "" if cleaned in ("", "~") else cleaned


def normalize_component_manufacturer(name: str) -> str:
    """Normalize a component manufacturer string for equality comparison.

    Handles case, diacritics, punctuation, parenthetical annotations (such as
    LCSC bilingual names ``MORNSUN(金升阳)``), trailing legal suffixes
    (``Co., Ltd.``, ``Inc.``, ``GmbH``, ``N.V.``, ...), and well-known brand
    aliases (e.g. ``TI`` / ``Texas Instruments``).  Returns ``""`` for empty
    or ``~`` placeholders.
    """
    cleaned = _clean_field(name)
    if not cleaned:
        return ""

    stripped_parens = _PAREN_SEGMENT_RE.sub(" ", cleaned).strip()
    base = stripped_parens if stripped_parens else cleaned

    ascii_folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", base) if unicodedata.category(ch) != "Mn"
    ).lower()
    tokens = [t for t in _NON_ALNUM_RE.split(ascii_folded) if t]
    if not tokens:
        return ""

    while len(tokens) > 1:
        if len(tokens) > 2 and (tokens[-2], tokens[-1]) in _LEGAL_SUFFIX_PAIRS:
            tokens.pop()
            tokens.pop()
            continue
        if tokens[-1] in _LEGAL_SUFFIXES:
            tokens.pop()
            continue
        break

    joined = " ".join(tokens)
    if joined in _MANUFACTURER_ALIASES:
        return _MANUFACTURER_ALIASES[joined]

    token_tuple = tuple(tokens)
    for prefix, canonical in _BRAND_PREFIX_ALIASES:
        if len(token_tuple) > len(prefix) and token_tuple[: len(prefix)] == prefix:
            return canonical

    return joined


def infer_manufacturer_from_datasheet(datasheet_url: str) -> str | None:
    """Identify a component manufacturer from a manufacturer-owned datasheet URL.

    Returns the manufacturer display name only when the URL uses ``http`` or
    ``https`` and its hostname is an exact match or subdomain of a known
    manufacturer domain.  Distributor mirrors (``datasheet.lcsc.com``,
    ``digikey.com``, ``mouser.com``, ...), unknown hosts, local paths, and
    empty/``~`` placeholders return ``None``.
    """
    cleaned = _clean_field(datasheet_url)
    if not cleaned:
        return None
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None

    labels = host.split(".")
    for start in range(len(labels) - 1):
        candidate = ".".join(labels[start:])
        maker = _DATASHEET_HOST_TO_MAKER.get(candidate)
        if maker is not None:
            return maker
    return None


@dataclass(frozen=True)
class MakerConflict:
    """A purchasing review item when design and catalog manufacturers disagree.

    Always surfaced as a WARN review item (never FAIL) showing both makers
    and both datasheet links so the designer can compare pinout, case
    dimensions, and application requirements before ordering.
    """

    kind: MakerConflictKind
    design_manufacturer: str
    design_manufacturer_source: Literal["manufacturer_field", "datasheet_url"]
    design_datasheet: str
    catalog_manufacturer: str
    catalog_datasheet: str

    def describe(self) -> str:
        """Human-readable review line showing both makers and both datasheet links."""
        if self.design_manufacturer_source == "datasheet_url":
            design_label = f"manufacturer empty, datasheet identifies {self.design_manufacturer}"
        else:
            design_label = self.design_manufacturer
        design_ds = self.design_datasheet or "(none)"
        catalog_ds = self.catalog_datasheet or "(none)"
        return (
            f"design: {design_label} [datasheet: {design_ds}] "
            f"vs catalog: {self.catalog_manufacturer} [datasheet: {catalog_ds}]"
        )


def find_maker_conflict(
    item_manufacturer: str,
    item_datasheet: str,
    part: Part,
) -> MakerConflict | None:
    """Check whether a BOM row's manufacturer or datasheet disagrees with ``part``.

    Two finding kinds (Issue #11477):
    1. Explicit contradiction: both BOM ``manufacturer`` and catalog
       ``part.manufacturer`` are non-empty and differ after normalization.
    2. Empty BOM ``manufacturer`` + positively identified manufacturer-owned
       datasheet URL whose maker differs from ``part.manufacturer``.

    Stays quiet (returns ``None``) whenever catalog manufacturer is empty,
    manufacturers agree after normalization, or the datasheet URL points to a
    distributor mirror, an unknown host, or an empty/``~`` placeholder.
    """
    catalog_raw = _clean_field(part.manufacturer)
    catalog_norm = normalize_component_manufacturer(catalog_raw)
    if not catalog_norm:
        return None

    design_mfr_raw = _clean_field(item_manufacturer)
    design_ds = _clean_field(item_datasheet)
    catalog_ds = _clean_field(part.datasheet_url)

    if design_mfr_raw:
        design_norm = normalize_component_manufacturer(design_mfr_raw)
        if design_norm and design_norm != catalog_norm:
            return MakerConflict(
                kind="manufacturer_mismatch",
                design_manufacturer=design_mfr_raw,
                design_manufacturer_source="manufacturer_field",
                design_datasheet=design_ds,
                catalog_manufacturer=catalog_raw,
                catalog_datasheet=catalog_ds,
            )
        return None

    inferred_maker = infer_manufacturer_from_datasheet(design_ds)
    if inferred_maker is None:
        return None
    inferred_norm = normalize_component_manufacturer(inferred_maker)
    if inferred_norm and inferred_norm != catalog_norm:
        return MakerConflict(
            kind="datasheet_maker_mismatch",
            design_manufacturer=inferred_maker,
            design_manufacturer_source="datasheet_url",
            design_datasheet=design_ds,
            catalog_manufacturer=catalog_raw,
            catalog_datasheet=catalog_ds,
        )
    return None
