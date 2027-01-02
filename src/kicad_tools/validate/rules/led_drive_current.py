"""LED drive-current advisory check (``led_drive_current``).

Issue #11680: indicator LEDs frequently ship brighter than intended when a
generic series resistor (for example 330 ohm on 3.3 V -> ~3.94 mA) is left in
place instead of sizing for a modern 0.5-1 mA indicator target.

For each populated LED footprint on the PCB this rule:

1. Traces the single series resistor and outer supply/return nets.
2. Resolves supply voltage from an optional project net-voltage map, a named
   power net (``+3.3V``, ``3V3``, ``V3P3``, ``+5V``, ...), or a driving IC's
   unambiguous I/O supply rail.
3. Resolves forward voltage ``Vf`` from per-reference config, a footprint
   ``Vf`` / ``Forward_Voltage`` property, or a per-colour default table,
   explicitly reporting which source was used.
4. Computes ``I = (Vsupply - Vf) / R`` plus resistor and LED power, compares
   against ``led.target_ma`` (default 1.0 mA) within ``led.tolerance``
   (default +/-50%), and suggests the nearest E24 resistor value in the
   warning message.
5. Suppresses warnings for LEDs carrying an override (``bright: true`` or a
   per-reference ``target_ma`` that encompasses the actual current).
6. Emits an ``info``-severity ``led_drive_current_unchecked`` finding stating
   "not checked" and the reason for every LED whose current path cannot be
   resolved, rather than silently skipping it.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from ...router.net_class import is_ground_rail_name, is_zero_volt_name, rail_voltage_from_name
from ..violations import DRCResults, DRCViolation
from .base import DRCRule

if TYPE_CHECKING:
    from kicad_tools.manufacturers import DesignRules
    from kicad_tools.schema.pcb import PCB, Footprint, Pad

LED_DRIVE_CURRENT_RULE_ID = "led_drive_current"
LED_DRIVE_CURRENT_UNCHECKED_RULE_ID = "led_drive_current_unchecked"

DEFAULT_TARGET_MA: float = 1.0
DEFAULT_TOLERANCE: float = 0.5
DEFAULT_UNSPECIFIED_VF: float = 2.0

DEFAULT_VF_BY_COLOUR: dict[str, float] = {
    "ir": 1.2,
    "red": 2.0,
    "amber": 2.0,
    "orange": 2.0,
    "yellow": 2.0,
    "green": 2.1,
    "ingan_green": 3.0,
    "blue": 3.0,
    "white": 3.0,
    "cyan": 3.0,
    "uv": 3.2,
}

E24_SERIES: tuple[float, ...] = (
    1.0,
    1.1,
    1.2,
    1.3,
    1.5,
    1.6,
    1.8,
    2.0,
    2.2,
    2.4,
    2.7,
    3.0,
    3.3,
    3.6,
    3.9,
    4.3,
    4.7,
    5.1,
    5.6,
    6.2,
    6.8,
    7.5,
    8.2,
    9.1,
)

EvaluationStatus = Literal["ok", "warning", "overridden", "not_checked"]

_LED_REF_RE = re.compile(r"^LED(?:\d|_|-|$)", re.IGNORECASE)
_DIODE_CLASS_REF_RE = re.compile(r"^(?:D|DS|LD|CR)\d", re.IGNORECASE)
_LED_TOKEN_RE = re.compile(r"(?:^|[^A-Za-z])LED(?:$|[^A-Za-z])", re.IGNORECASE)
_LED_CAMEL_RE = re.compile(r"(?<=[a-z])LED(?:$|[^A-Za-z])")

_RES_REF_RE = re.compile(r"^R\d", re.IGNORECASE)
_IC_REF_RE = re.compile(r"^(?:U|IC)\d", re.IGNORECASE)
_TRANSISTOR_REF_RE = re.compile(r"^Q\d", re.IGNORECASE)
_PROBE_REF_RE = re.compile(r"^(?:TP|FID|MH|H)\d", re.IGNORECASE)

_GROUND_NET_RE = re.compile(
    r"^(?:(?:[ADP]?(?:GND|VSS)|(?:GND|VSS)_?[ADP])(?:_?[0-9]+)?|GROUND)$",
    re.IGNORECASE,
)

_IO_SUPPLY_PIN_RE = re.compile(
    r"^(?:VDDIO|VCCIO|VIO|OVDD|IOVDD|VCCO|VDD_IO|VCC_IO)[0-9_A-Z]*$",
    re.IGNORECASE,
)
_POWER_PIN_RE = re.compile(
    r"^(?:VDD|VCC|AVDD|DVDD|AVCC|DVCC|V\+|VIN|VSUP)[0-9_A-Z]*$",
    re.IGNORECASE,
)

# Return pins whose names carry no ground word, including exposed pads.
_RETURN_PIN_RE = re.compile(
    r"^(?:EP(?:AD)?|PAD|TH(?:ERMAL)?_?PAD|RTN|RETURN|COM|V-|VEE)(?:_?\d+)?$",
    re.IGNORECASE,
)
# KiCad types that say nothing about whether a pin is a supply. Libraries give
# the second and later pins of a stacked supply the type "passive".
_UNTYPED_PINS = {"", "passive", "unspecified", "free"}

_RES_NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"
_RES_OHM = r"(?i:Ω|ohms?|R)"
_RES_UNIT = rf"(?:[kKmMgG](?:\s*{_RES_OHM})?|{_RES_OHM})"
# Chip sizes are listed because any four digits could be a second resistance:
# ``1k3/2512`` names a package, ``1k3/4700`` does not.
_RES_SIZE = (
    r"(?:01005|0201|0402|0603|0612|0805|0815|0830|1020|1206|1210|1218|1225|1806|1808|1812"
    r"|2010|2512|2725|2726|2728|2816|2817|3920|3921|4020|4026|4527|5930|5931)"
    rf"(?![\w.]|\s*{_RES_UNIT}(?!\w))"
)
# A rating that may follow a resistance: tolerance, power, voltage, current,
# temperature coefficient or chip size. Only wattages may be fractions
# (1/N or 3/4): the 330 in 330/1% or 330/1W is a resistance with its own rating.
_RES_RATING = (
    r"(?:(?:1/(?:[2-9]|[1-9]\d)|3/4)\s*(?i:W(?:atts?)?)\b"
    rf"|(?:(?:±|\+/-)\s*)?{_RES_NUMBER}\s*"
    rf"(?:%|(?i:ppm|[mk]?(?:W(?:atts?)?|V|A))\b)|{_RES_SIZE})"
)
# A bare number must stand alone or precede a rating (10 1%, never 10 nF
# or 1/4W). Only a value with a unit may take slash ratings (0.1R/1%/1/4W).
_RES_BARE_TAIL_RE = re.compile(rf"$|[,;]?\s+{_RES_RATING}")
_RES_UNIT_TAIL_RE = re.compile(rf"(?:\s*/\s*{_RES_RATING})*(?!\s*/)(?=$|[\s,;(±]|\+/-)")
_RES_FIELD_RE = re.compile(rf"[/,;]\s*(?P<rating>{_RES_RATING})?")
# Match one value at a time. The leading zero on a shunt distinguishes R005
# from reference-like R1 and R10.
_RES_VALUE_RE = re.compile(
    r"(?:(?P<whole>\d+)(?P<mark>[rRkKmMgG])(?P<frac>\d+)"
    r"|[rR](?P<shunt>0\d+)"
    rf"|(?P<number>{_RES_NUMBER})\s*(?P<unit>{_RES_UNIT})"
    rf"|(?P<bare>{_RES_NUMBER}))"
    r"(?![\w.])"
)
_RES_SCALE = {"m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "g": 1e9, "G": 1e9}
_VOLTAGE_VAL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(m)?\s*(?:V|volt|volts)?$", re.IGNORECASE)
_CURRENT_MA_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(u|μ|m)?\s*(?:A)?$", re.IGNORECASE)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

_COLOUR_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "ir",
        "IR",
        re.compile(r"(?:^|[^a-z])(?:infrared|ir)(?:[^a-z]|$)", re.IGNORECASE),
    ),
    (
        "ingan_green",
        "InGaN green",
        re.compile(
            r"(?:^|[^a-z])(?:ingan|emerald|pure[\s_-]*green|true[\s_-]*green)(?:[^a-z]|$)",
            re.IGNORECASE,
        ),
    ),
    ("red", "red", re.compile(r"(?:^|[^a-z])red(?:[^a-z]|$)", re.IGNORECASE)),
    ("amber", "amber", re.compile(r"(?:^|[^a-z])amber(?:[^a-z]|$)", re.IGNORECASE)),
    ("orange", "orange", re.compile(r"(?:^|[^a-z])orange(?:[^a-z]|$)", re.IGNORECASE)),
    ("yellow", "yellow", re.compile(r"(?:^|[^a-z])yellow(?:[^a-z]|$)", re.IGNORECASE)),
    ("green", "green", re.compile(r"(?:^|[^a-z])green(?:[^a-z]|$)", re.IGNORECASE)),
    ("blue", "blue", re.compile(r"(?:^|[^a-z])blue(?:[^a-z]|$)", re.IGNORECASE)),
    ("white", "white", re.compile(r"(?:^|[^a-z])white(?:[^a-z]|$)", re.IGNORECASE)),
    ("cyan", "cyan", re.compile(r"(?:^|[^a-z])cyan(?:[^a-z]|$)", re.IGNORECASE)),
    (
        "uv",
        "UV/violet",
        re.compile(r"(?:^|[^a-z])(?:ultraviolet|uv|violet|purple)(?:[^a-z]|$)", re.IGNORECASE),
    ),
)


@dataclass(frozen=True)
class LedOverride:
    """Per-reference LED check override."""

    bright: bool = False
    target_ma: float | None = None
    tolerance: float | None = None
    vf: float | None = None

    def __post_init__(self) -> None:
        if self.target_ma is not None and (
            not math.isfinite(self.target_ma) or self.target_ma <= 0
        ):
            raise ValueError(f"target_ma must be finite and positive, got {self.target_ma!r}")
        if self.tolerance is not None and (not math.isfinite(self.tolerance) or self.tolerance < 0):
            raise ValueError(f"tolerance must be finite and >= 0, got {self.tolerance!r}")
        if self.vf is not None and (not math.isfinite(self.vf) or self.vf <= 0):
            raise ValueError(f"vf must be finite and positive, got {self.vf!r}")


@dataclass(frozen=True)
class LedDriveCurrentConfig:
    """Configuration for :class:`LedDriveCurrentRule`."""

    target_ma: float = DEFAULT_TARGET_MA
    tolerance: float = DEFAULT_TOLERANCE
    net_voltages: Mapping[str, float] = field(default_factory=dict)
    net_voltage_ranges: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    overrides: Mapping[str, LedOverride] = field(default_factory=dict)
    severity: str = "warning"
    junction_nets: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not math.isfinite(self.target_ma) or self.target_ma <= 0:
            raise ValueError(f"target_ma must be finite and positive, got {self.target_ma!r}")
        if not math.isfinite(self.tolerance) or self.tolerance < 0:
            raise ValueError(f"tolerance must be finite and >= 0, got {self.tolerance!r}")
        if self.severity not in ("error", "warning", "info"):
            raise ValueError(f"invalid severity {self.severity!r}")


@dataclass(frozen=True)
class LedEvaluation:
    """Evaluation outcome for a single LED on the PCB."""

    reference: str
    status: EvaluationStatus
    resistor_ref: str | None = None
    resistance_ohms: float | None = None
    supply_net: str | None = None
    supply_voltage_v: float | None = None
    supply_source: str | None = None
    vf_v: float | None = None
    vf_source: str | None = None
    current_ma: float | None = None
    target_ma: float | None = None
    tolerance: float | None = None
    power_resistor_mw: float | None = None
    power_led_mw: float | None = None
    suggested_e24_ohms: float | None = None
    reason: str | None = None
    location: tuple[float, float] | None = None
    layer: str | None = None
    mid_net: str | None = None
    led_nets: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-friendly dictionary."""
        return {
            "reference": self.reference,
            "status": self.status,
            "resistor_ref": self.resistor_ref,
            "resistance_ohms": self.resistance_ohms,
            "supply_net": self.supply_net,
            "supply_voltage_v": self.supply_voltage_v,
            "supply_source": self.supply_source,
            "vf_v": self.vf_v,
            "vf_source": self.vf_source,
            "current_ma": None if self.current_ma is None else round(self.current_ma, 4),
            "target_ma": self.target_ma,
            "tolerance": self.tolerance,
            "power_resistor_mw": (
                None if self.power_resistor_mw is None else round(self.power_resistor_mw, 4)
            ),
            "power_led_mw": None if self.power_led_mw is None else round(self.power_led_mw, 4),
            "suggested_e24_ohms": self.suggested_e24_ohms,
            "reason": self.reason,
        }


def _has_led_token(text: str) -> bool:
    if not text:
        return False
    return bool(_LED_TOKEN_RE.search(text) or _LED_CAMEL_RE.search(text))


def _get_property_ci(fp: Footprint, *names: str) -> tuple[str | None, str | None]:
    props = getattr(fp, "properties", None) or {}
    for name in names:
        if name in props:
            return name, props[name]
    wanted = {n.lower() for n in names}
    for key, val in props.items():
        if key.lower() in wanted:
            return key, val
    return None, None


def is_led_footprint(fp: Footprint) -> bool:
    """Return True if ``fp`` represents a populated LED component."""
    ref = (fp.reference or "").strip()
    if not ref or ref.startswith("#") or getattr(fp, "dnp", False):
        return False
    if _LED_REF_RE.match(ref):
        return True
    if _has_led_token(fp.name or "") or any(_has_led_token(c) for c in fp.component_classes):
        return True
    _, cls_val = _get_property_ci(fp, "Component_Class", "ComponentClass", "Class", "Category")
    if cls_val and _has_led_token(cls_val):
        return True
    if _DIODE_CLASS_REF_RE.match(ref):
        _, desc_prop = _get_property_ci(fp, "Description")
        for text in (fp.value or "", fp.description or "", fp.tags or "", desc_prop or ""):
            if _has_led_token(text):
                return True
    return False


def is_resistor_footprint(fp: Footprint) -> bool:
    """Return True if ``fp`` is a fixed resistor footprint."""
    ref = (fp.reference or "").strip()
    if not ref or ref.startswith("#"):
        return False
    upper_ref = ref.upper()
    if upper_ref.startswith(("RV", "RN")):
        return False
    if _RES_REF_RE.match(ref):
        return True
    lib = (fp.name or "").split(":")[0].lower()
    return lib.startswith("resistor")


def _is_ic_footprint(fp: Footprint) -> bool:
    ref = (fp.reference or "").strip()
    if not ref or ref.startswith("#"):
        return False
    if _IC_REF_RE.match(ref):
        return True
    copper_pad_nums = {
        p.number
        for p in fp.pads
        if p.type != "np_thru_hole" and any(layer.endswith(".Cu") for layer in p.layers)
    }
    if len(copper_pad_nums) >= 4 and not is_led_footprint(fp) and not is_resistor_footprint(fp):
        lib = (fp.name or "").split(":")[0].lower()
        return lib.startswith(("package_", "ic_", "mcu_", "rf_"))
    return False


def _is_transistor_footprint(fp: Footprint) -> bool:
    ref = (fp.reference or "").strip()
    return bool(_TRANSISTOR_REF_RE.match(ref))


def _is_probe_or_mechanical(fp: Footprint) -> bool:
    ref = (fp.reference or "").strip()
    if _PROBE_REF_RE.match(ref):
        return True
    lib = (fp.name or "").split(":")[0].lower()
    return lib.startswith(("testpoint", "fiducial", "mountinghole", "mechanical"))


def _is_ground_net(net_name: str | None) -> bool:
    if not net_name:
        return False
    leaf = net_name.strip().rsplit("/", 1)[-1]
    return bool(_GROUND_NET_RE.match(leaf)) or is_zero_volt_name(net_name)


def _is_return_pin(pin_name: str | None) -> bool:
    """Whether a pin function names an IC's ground, such as ``GNDPWR`` or ``GND/EP``."""
    return any(
        _is_ground_net(part) or is_ground_rail_name(part) or bool(_RETURN_PIN_RE.match(part))
        for part in (pin_name or "").strip().split("/")
    )


def parse_resistance_ohms(raw: str | None) -> float | None:
    """Parse a resistor value string into ohms, or ``None`` if unparseable.

    A rating or note may follow the value (``5 mΩ, 1% 1W``). Reject unknown
    units and values with a second resistance after a slash, comma or
    semicolon (``1k3/4700 Ω``, ``R005,R010`` or ``1k3;330``).
    """
    text = (raw or "").strip()
    match = _RES_VALUE_RE.match(text)
    if match is None:
        return None

    tail_re = _RES_BARE_TAIL_RE if match["bare"] else _RES_UNIT_TAIL_RE
    tail = tail_re.match(text, match.end())
    if tail is None:
        return None

    # Check every remaining field, even after a tolerance. Consume ratings
    # and chip sizes first so 1/4 W and 0603 cannot look like bare ohms.
    for suffix in _RES_FIELD_RE.finditer(text, tail.end()):
        if not suffix["rating"] and _RES_VALUE_RE.match(text, suffix.end()):
            return None

    if match["bare"]:
        return float(match["bare"])
    if match["shunt"]:
        return float(f"0.{match['shunt']}")
    number = match["number"] or f"{match['whole']}.{match['frac']}"
    unit = match["mark"] or match["unit"]
    return float(number) * _RES_SCALE.get(unit[0], 1.0)


def parse_voltage_volts(raw: str | None) -> float | None:
    """Parse a voltage property string (e.g. ``'2.0V'``, ``'2.0'``, ``'1800mV'``) into volts."""
    if not raw:
        return None
    text = raw.strip()
    m = _VOLTAGE_VAL_RE.match(text)
    if not m:
        return None
    val = float(m.group(1))
    if m.group(2):
        val *= 1e-3
    return val if math.isfinite(val) and val > 0 else None


def parse_current_ma(raw: str | None) -> float | None:
    """Parse a current string (e.g. ``'4.0'``, ``'4mA'``, ``'500uA'``) into milliamps."""
    if not raw:
        return None
    text = raw.strip()
    m = _CURRENT_MA_RE.match(text)
    if not m:
        return None
    val = float(m.group(1))
    # Fold case and the micro-sign / Greek-mu code points (U+00B5, U+03BC,
    # U+039C) so every spelling the regex accepts scales identically.
    prefix = (m.group(2) or "").casefold()
    if prefix in ("u", "\u00b5", "\u03bc"):
        val *= 1e-3
    elif prefix == "" and text.upper().endswith("A") and not text.upper().endswith("MA"):
        val *= 1e3
    return val if math.isfinite(val) and val > 0 else None


def nearest_e24(ohms: float) -> float:
    """Return the nearest standard E24 resistance value (ohms) by relative distance."""
    if not math.isfinite(ohms) or ohms <= 0:
        raise ValueError(f"ohms must be finite and positive, got {ohms!r}")
    decade = math.floor(math.log10(ohms))
    best_val = 0.0
    best_err = float("inf")
    best_abs = float("inf")
    for exp in (decade - 1, decade, decade + 1):
        scale = 10.0**exp
        decimals = max(0, 2 - exp)
        for mantissa in E24_SERIES:
            cand = round(mantissa * scale, decimals)
            if cand <= 0:
                continue
            err = abs(math.log(cand / ohms))
            abs_err = abs(cand - ohms)
            if err < best_err - 1e-12 or (abs(err - best_err) <= 1e-12 and abs_err < best_abs):
                best_err = err
                best_abs = abs_err
                best_val = cand
    return best_val


def format_resistance(ohms: float) -> str:
    """Format a resistance in ohms concisely (e.g. ``330 Ω``, ``1.3 kΩ``)."""
    if ohms >= 1e6:
        return f"{ohms / 1e6:g} MΩ"
    if ohms >= 1e3:
        return f"{ohms / 1e3:g} kΩ"
    return f"{ohms:g} Ω"


def resolve_led_vf(fp: Footprint, override: LedOverride | None = None) -> tuple[float, str]:
    """Resolve an LED's forward voltage (V) and a human-readable source tag."""
    if override is not None and override.vf is not None:
        return override.vf, "config override"

    prop_name, prop_val = _get_property_ci(fp, "Vf", "V_f", "Forward_Voltage", "ForwardVoltage")
    if prop_name is not None and prop_val:
        parsed = parse_voltage_volts(prop_val)
        if parsed is not None:
            return parsed, f"footprint property '{prop_name}'"

    _, colour_prop = _get_property_ci(fp, "Color", "Colour")
    _, desc_prop = _get_property_ci(fp, "Description")
    search_fields = (
        colour_prop or "",
        fp.value or "",
        fp.description or "",
        desc_prop or "",
        fp.tags or "",
        fp.name or "",
    )
    for field_text in search_fields:
        if not field_text:
            continue
        for key, label, pattern in _COLOUR_PATTERNS:
            if pattern.search(field_text):
                return DEFAULT_VF_BY_COLOUR[key], f"default: {label}"

    return DEFAULT_UNSPECIFIED_VF, "default: unspecified colour"


def _resolve_effective_override(
    fp: Footprint,
    config: LedDriveCurrentConfig,
) -> LedOverride:
    cfg_ov = config.overrides.get(fp.reference)
    if cfg_ov is None:
        ref_lower = fp.reference.lower()
        for k, v in config.overrides.items():
            if k.lower() == ref_lower:
                cfg_ov = v
                break

    bright = False
    target_ma: float | None = None
    tolerance: float | None = None
    vf: float | None = None

    _, bright_prop = _get_property_ci(fp, "KCT_LED_Bright", "LED_Bright", "bright")
    if bright_prop is not None:
        low = bright_prop.strip().lower()
        if low in _TRUTHY:
            bright = True
        elif low in _FALSY:
            bright = False

    _, target_prop = _get_property_ci(fp, "KCT_LED_Target_mA", "LED_Target_mA", "target_ma")
    if target_prop is not None:
        parsed_target = parse_current_ma(target_prop)
        if parsed_target is not None:
            target_ma = parsed_target

    if cfg_ov is not None:
        if cfg_ov.bright:
            bright = True
        if cfg_ov.target_ma is not None:
            target_ma = cfg_ov.target_ma
        if cfg_ov.tolerance is not None:
            tolerance = cfg_ov.tolerance
        if cfg_ov.vf is not None:
            vf = cfg_ov.vf

    return LedOverride(bright=bright, target_ma=target_ma, tolerance=tolerance, vf=vf)


VoltageLookup = Callable[[str], tuple[float | None, str | None]]


def _net_voltage_bounds(
    net_name: str, config: LedDriveCurrentConfig, voltage: VoltageLookup
) -> tuple[float, float] | None:
    if net_name in config.net_voltage_ranges:
        return config.net_voltage_ranges[net_name]
    value, _ = voltage(net_name)
    return (value, value) if value is not None else None


def _copper_pad_nets(fp: Footprint) -> tuple[list[str], list[str], bool]:
    """Return ``(distinct_pad_nums, distinct_nonempty_nets, has_unconnected_pad)``."""
    pad_nums: list[str] = []
    seen_pads: set[str] = set()
    nets: list[str] = []
    seen_nets: set[str] = set()
    has_unconnected = False

    for pad in fp.pads:
        if pad.type == "np_thru_hole":
            continue
        if not any(layer.endswith(".Cu") for layer in pad.layers):
            continue
        if pad.number not in seen_pads:
            seen_pads.add(pad.number)
            pad_nums.append(pad.number)
        net_name = (pad.net_name or "").strip()
        if not net_name:
            has_unconnected = True
        elif net_name not in seen_nets:
            seen_nets.add(net_name)
            nets.append(net_name)
    return pad_nums, nets, has_unconnected


def _has_ground_connection(fp: Footprint, voltage: VoltageLookup) -> bool:
    for pad in fp.pads:
        terminal = (pad.pinfunction or "").upper()
        ground_pin = (
            _is_ic_footprint(fp) and (pad.pintype == "power_in" or _is_return_pin(terminal))
        ) or (_is_transistor_footprint(fp) and terminal in {"S", "SOURCE", "E", "EMITTER"})
        if ground_pin and pad.net_name and voltage(pad.net_name.strip())[0] == 0.0:
            return True
    return False


def _resolve_ic_io_voltage(
    ic_fp: Footprint, voltage: VoltageLookup
) -> tuple[float | None, str | None, str | None]:
    """Prefer dedicated I/O rails, falling back to other power pins."""
    io_pads = [
        pad for pad in ic_fp.pads if _IO_SUPPLY_PIN_RE.match((pad.pinfunction or "").strip())
    ]
    power_pads = io_pads or [
        pad
        for pad in ic_fp.pads
        if (pad.pintype or "").strip().lower() == "power_in"
        or _POWER_PIN_RE.match((pad.pinfunction or "").strip())
    ]
    candidates: list[tuple[float, str]] = []
    for pad in power_pads:
        net_name = (pad.net_name or "").strip()
        if not io_pads and (_is_return_pin(pad.pinfunction) or _is_ground_net(net_name)):
            continue
        v, _ = voltage(net_name)
        if v is not None and v > 0:
            candidates.append((v, net_name))
        elif v is None or io_pads:
            return None, None, f"unknown I/O supply voltage for {pad.pinfunction} on '{net_name}'"

    if candidates:
        distinct_v: dict[int, tuple[float, str]] = {}
        for v, net_name in candidates:
            key = round(v * 1000)
            distinct_v.setdefault(key, (v, net_name))
        if len(distinct_v) == 1:
            v, net_name = next(iter(distinct_v.values()))
            return v, net_name, None
        rails = ", ".join(sorted({n for _, n in candidates}))
        return (
            None,
            None,
            f"ambiguous I/O supply rails ({rails})",
        )

    return None, None, "unknown I/O supply voltage"


def _anode_net(fp: Footprint, nets: list[str]) -> str | None:
    candidates = set()
    for pad in fp.pads:
        if pad.net_name not in nets:
            continue
        terminal = (pad.pinfunction or pad.number).upper()
        if terminal in {"A", "ANODE"}:
            candidates.add(pad.net_name)
        elif terminal in {"K", "C", "CATHODE"}:
            candidates.update(net for net in nets if net != pad.net_name)
    if len(candidates) == 1:
        return candidates.pop()
    # Standard KiCad two-pin LED footprints use pad 1 = K, pad 2 = A.
    if not candidates and fp.name.startswith(("LED_SMD:", "LED_THT:")):
        return next((p.net_name for p in fp.pads if p.number == "2"), None)
    return None


def _can_drive(fp: Footprint, net: str, *, sink: bool) -> bool:
    if fp.dnp:
        return False
    for pad in fp.pads:
        if pad.net_name != net:
            continue
        if _is_ic_footprint(fp):
            types = {"output", "bidirectional", "tri_state"}
            types.add("open_collector" if sink else "open_emitter")
            if pad.pintype in types:
                return True
        elif sink and _is_transistor_footprint(fp):
            if (pad.pinfunction or "").upper() in {"D", "DRAIN", "C", "COLLECTOR"}:
                return True
    return False


def _powers_ic(pad: Pad) -> bool:
    """Whether an IC draws its supply, not its ground return, through this pad."""
    name = (pad.pinfunction or "").strip()
    pin_type = (pad.pintype or "").strip().lower()
    if _is_return_pin(name):
        return False
    if pin_type in _UNTYPED_PINS:
        return bool(_IO_SUPPLY_PIN_RE.match(name) or _POWER_PIN_RE.match(name))
    # A typed signal pin is not a supply, even when it is called VDD_OK.
    return pin_type == "power_in"


def _has_signal_driver(
    net: str, net_index: dict[str, list[Footprint]], fixed_voltage: VoltageLookup
) -> bool:
    """A GPIO or low-side switch can drive a net named after its supply."""
    fitted = [fp for fp in net_index.get(net, ()) if not fp.dnp]
    pads = [(fp, pad) for fp in fitted for pad in fp.pads if (pad.net_name or "").strip() == net]
    if any(pad.pintype == "power_out" for _, pad in pads):
        return False
    # A drain can also feed a switched supply. Only a grounded source (or
    # emitter) identifies a low-side switch. It outranks the loads on the net,
    # because their ground pins sit on a switched return such as 12V_RTN.
    if any(
        _is_transistor_footprint(fp)
        and _can_drive(fp, net, sink=True)
        and _has_ground_connection(fp, fixed_voltage)
        for fp in fitted
    ):
        return True
    if any(_is_ic_footprint(fp) and _powers_ic(pad) for fp, pad in pads):
        # A GPIO here is strapped to the rail; it does not set its voltage.
        return False
    return any(
        _is_ic_footprint(fp) and (_can_drive(fp, net, sink=False) or _can_drive(fp, net, sink=True))
        for fp in fitted
    )


def _has_forward_control(
    fp: Footprint, net_index: dict[str, list[Footprint]], voltage: VoltageLookup
) -> bool:
    """Check for a positive control voltage or a GPIO capable of sourcing it."""
    for pad in fp.pads:
        if (pad.pinfunction or "").upper() not in {"G", "GATE", "B", "BASE"} or not pad.net_name:
            continue
        level, _ = voltage(pad.net_name)
        if level is not None:
            return level > 0.0
        for peer in net_index.get(pad.net_name, ()):
            if _can_drive(peer, pad.net_name, sink=False):
                drive_voltage, _, _ = _resolve_ic_io_voltage(peer, voltage)
                if drive_voltage is not None:
                    return True
    return False


def _build_net_index(pcb: PCB) -> dict[str, list[Footprint]]:
    index: dict[str, list[Footprint]] = {}
    for fp in pcb.footprints:
        seen: set[str] = set()
        for pad in fp.pads:
            if pad.type == "np_thru_hole":
                continue
            if not any(layer.endswith(".Cu") for layer in pad.layers):
                continue
            net_name = (pad.net_name or "").strip()
            if net_name and net_name not in seen:
                seen.add(net_name)
                index.setdefault(net_name, []).append(fp)
    return index


class _UnresolvedRange(Exception):
    """A voltage needed by this path still has two possible endpoints."""


def _evaluate_single_led(
    led_fp: Footprint,
    net_index: dict[str, list[Footprint]],
    config: LedDriveCurrentConfig,
) -> LedEvaluation:
    """Branch on a voltage range only when this LED's drive path reads it."""

    def evaluate(corner: dict[str, float]) -> LedEvaluation:
        def fixed_voltage(net: str) -> tuple[float | None, str | None]:
            # Checking a switch's ground return must not recurse into driver lookup.
            if net in corner:
                return corner[net], f"voltage map ('{net}')"
            if net in config.net_voltage_ranges:
                raise _UnresolvedRange(net)
            if net in config.net_voltages:
                return config.net_voltages[net], f"voltage map ('{net}')"
            if _is_ground_net(net):
                return 0.0, f"ground ('{net}')"
            return None, None

        def voltage(net: str) -> tuple[float | None, str | None]:
            value, source = fixed_voltage(net)
            if value is not None:
                return value, source
            inferred = rail_voltage_from_name(net)
            if inferred is None or _has_signal_driver(net, net_index, fixed_voltage):
                # Even a short name like 12VS can be a switched return.
                # Leave driven endpoints to the GPIO and transistor checks.
                return None, None
            return inferred, f"net '{net}'"

        try:
            return _evaluate_single_led_at(led_fp, net_index, config, voltage)
        except _UnresolvedRange as missing:
            net = missing.args[0]
        return max(
            (evaluate({**corner, net: v}) for v in dict.fromkeys(config.net_voltage_ranges[net])),
            key=_corner_priority,
        )

    return evaluate({})


def _corner_priority(result: LedEvaluation) -> tuple[int, float]:
    # A proven warning takes precedence over an indeterminate corner. Equal
    # potentials represent an inactive branch and yield to a measured corner.
    if result.status == "warning":
        return 3, result.current_ma or 0.0
    if result.status == "not_checked":
        degenerate = (result.reason or "").startswith("both ends at same potential")
        return (0 if degenerate else 2), 0.0
    return 1, result.current_ma or 0.0


def _evaluate_single_led_at(
    led_fp: Footprint,
    net_index: dict[str, list[Footprint]],
    config: LedDriveCurrentConfig,
    voltage: VoltageLookup,
) -> LedEvaluation:
    ref = led_fp.reference.strip()
    override = _resolve_effective_override(led_fp, config)
    pad_nums, led_nets, has_unconnected = _copper_pad_nets(led_fp)

    def not_checked(
        reason: str,
        *,
        resistor_ref: str | None = None,
        mid_net: str | None = None,
    ) -> LedEvaluation:
        return LedEvaluation(
            reference=ref,
            status="not_checked",
            resistor_ref=resistor_ref,
            reason=reason,
            location=led_fp.position,
            layer=led_fp.layer,
            mid_net=mid_net,
            led_nets=tuple(led_nets),
        )

    if len(pad_nums) > 2:
        return not_checked(
            f"multi-pin LED package ({len(pad_nums)} pins); only 2-pin single LEDs are supported"
        )
    if len(led_nets) == 0:
        return not_checked("LED pads have no connected nets")
    if len(led_nets) == 1:
        if has_unconnected:
            return not_checked("LED has an unconnected pad")
        return not_checked(f"both LED pads share net '{led_nets[0]}'")
    if len(led_nets) > 2:
        return not_checked(f"LED connects to {len(led_nets)} distinct nets")

    led_net_set = set(led_nets)
    anode = _anode_net(led_fp, led_nets)
    cathode = next(net for net in led_nets if net != anode) if anode is not None else None
    vf_v, vf_source = resolve_led_vf(led_fp, override)
    series_candidates: list[tuple[Footprint, str, str, str]] = []
    dnp_resistors: list[tuple[Footprint, str]] = []
    ambiguity_reasons: list[str] = []

    for net_name in led_nets:
        if _is_ground_net(net_name):
            continue
        mapped = net_name in config.net_voltages or net_name in config.net_voltage_ranges
        if mapped:
            # Only an explicit junction declaration distinguishes a measurement
            # from a mapped supply or return, regardless of the net's name.
            if net_name not in config.junction_nets:
                continue
        elif rail_voltage_from_name(net_name, allow_qualifiers=False) is not None:
            # A plain rail is an endpoint. A name like 3V3_LED may be a junction.
            continue
        # A probe on a mapped node can also supply external current. Require
        # an exclusive LED/resistor junction before attributing its current.
        others = [
            fp
            for fp in net_index.get(net_name, ())
            if fp.reference != led_fp.reference and (mapped or not _is_probe_or_mechanical(fp))
        ]
        fitted = [fp for fp in others if not fp.dnp]
        # Inspect an unfitted resistor only to explain an otherwise open branch.
        others = fitted or [fp for fp in others if is_resistor_footprint(fp)]
        if not fitted and len(others) != 1:
            continue
        if not others:
            continue

        if len(others) == 1:
            peer = others[0]
            if is_resistor_footprint(peer):
                r_pads, r_nets, _ = _copper_pad_nets(peer)
                if len(r_pads) == 2 and len(r_nets) == 2 and set(r_nets) != led_net_set:
                    if peer.dnp:
                        dnp_resistors.append((peer, net_name))
                        continue
                    far_net = next(n for n in r_nets if n != net_name)
                    other_led_net = next(n for n in led_nets if n != net_name)
                    if mapped:
                        # A measured junction needs a plausible drive path through the
                        # resistor. A pull-up to an input alone cannot provide one.
                        far = _net_voltage_bounds(far_net, config, voltage)
                        if far is None and not any(
                            _can_drive(fp, far_net, sink=anode != net_name)
                            for fp in net_index.get(far_net, ())
                        ):
                            continue
                        # A mapped supply or return can also feed an independent
                        # load. Current through a series resistor must flow toward
                        # the anode or away from the cathode at this junction.
                        near = _net_voltage_bounds(net_name, config, voltage)
                        if (
                            near is not None
                            and far is not None
                            and (
                                (net_name == anode and far[1] <= near[0])
                                or (net_name == cathode and far[0] >= near[1])
                            )
                        ):
                            continue
                    series_candidates.append((peer, net_name, far_net, other_led_net))
                elif len(r_pads) > 2:
                    ambiguity_reasons.append(
                        f"connected to multi-pin resistor {peer.reference} on net '{net_name}'"
                    )
            elif peer.reference.upper().startswith("RN"):
                ambiguity_reasons.append(
                    f"connected to resistor network {peer.reference} on net '{net_name}'"
                )
        else:
            peer_leds = [fp.reference for fp in others if is_led_footprint(fp)]
            peer_resistors = [fp.reference for fp in others if is_resistor_footprint(fp)]
            if mapped and peer_resistors:
                probe_refs = [fp.reference for fp in others if _is_probe_or_mechanical(fp)]
                if probe_refs:
                    probes = ", ".join(sorted(probe_refs))
                    ambiguity_reasons.append(
                        f"possible external drive through {probes} on mapped net '{net_name}'"
                    )
            elif not mapped:
                if peer_leds:
                    ambiguity_reasons.append(
                        f"net '{net_name}' is shared with other LED(s) ({', '.join(sorted(peer_leds))})"
                    )
                elif len(peer_resistors) >= 2:
                    ambiguity_reasons.append(
                        f"multiple resistors ({', '.join(sorted(peer_resistors))}) connected on net '{net_name}'"
                    )

    if len(series_candidates) > 1:
        # A resistor from a named supply to ground may be a bleeder. Use
        # this only to break a tie: with a reversed LED, its only series
        # resistor can look exactly like a bleeder on a net such as 3V3_LED.
        preferred = []
        for candidate in series_candidates:
            _, junction, far_net, _ = candidate
            stated_v = rail_voltage_from_name(junction)
            if stated_v is not None and junction not in config.junction_nets:
                far = _net_voltage_bounds(far_net, config, voltage)
                if far is not None and (
                    (junction == anode and far[1] <= 0.0 < stated_v)
                    or (junction == cathode and stated_v < 0.0 <= far[0])
                ):
                    continue
            preferred.append(candidate)
        if len(preferred) != 1:
            r_refs = ", ".join(sorted(c[0].reference for c in series_candidates))
            return not_checked(f"multiple series resistors ({r_refs})")
        series_candidates = preferred
    if not series_candidates:
        if ambiguity_reasons:
            return not_checked(ambiguity_reasons[0])
        if len(dnp_resistors) == 1:
            unfitted, net = dnp_resistors[0]
            return not_checked(
                f"series resistor {unfitted.reference} is marked DNP",
                resistor_ref=unfitted.reference,
                mid_net=net,
            )
        return not_checked("no series resistor found")

    res_fp, mid_net, end_res, end_led = series_candidates[0]
    r_ref = res_fp.reference.strip()

    r_ohms = parse_resistance_ohms(res_fp.value)
    if r_ohms is None:
        return not_checked(
            f"unparseable series resistor value {r_ref}={res_fp.value!r}",
            resistor_ref=r_ref,
            mid_net=mid_net,
        )
    if r_ohms <= 0:
        return not_checked(
            f"series resistor {r_ref} has zero resistance ({res_fp.value!r})",
            resistor_ref=r_ref,
            mid_net=mid_net,
        )

    if end_res == end_led:
        return not_checked(
            f"both ends of LED/resistor branch connect to net '{end_res}'",
            resistor_ref=r_ref,
            mid_net=mid_net,
        )

    if anode is None:
        return not_checked("unknown LED polarity", resistor_ref=r_ref, mid_net=mid_net)

    resistor_on_anode = mid_net == anode
    v_res, src_res = voltage(end_res)
    v_led, src_led = voltage(end_led)
    cathode_voltage = v_led if resistor_on_anode else v_res

    supply_net: str | None = None
    supply_source: str | None = None

    if v_res is not None and v_led is not None:
        if v_res == v_led:
            return not_checked(
                f"both ends at same potential ({end_res}, {end_led} = {v_res:g} V)",
                resistor_ref=r_ref,
                mid_net=mid_net,
            )
        if abs(v_res) >= abs(v_led):
            supply_net, supply_source = end_res, src_res
        else:
            supply_net, supply_source = end_led, src_led
    elif cathode_voltage is not None:
        sig_net = end_res if resistor_on_anode else end_led
        peers = [
            fp
            for fp in net_index.get(sig_net, ())
            if fp.reference not in (ref, r_ref) and not _is_probe_or_mechanical(fp)
        ]
        ics = [fp for fp in peers if _can_drive(fp, sig_net, sink=False)]
        if len(ics) == 1:
            ic_fp = ics[0]
            ic_v, rail_net, err = _resolve_ic_io_voltage(ic_fp, voltage)
            if ic_v is None:
                return not_checked(
                    f"GPIO-driven by {ic_fp.reference} on net '{sig_net}' with {err}",
                    resistor_ref=r_ref,
                    mid_net=mid_net,
                )
            if resistor_on_anode:
                v_res = ic_v
            else:
                v_led = ic_v
            supply_net = sig_net
            supply_source = f"IC {ic_fp.reference} supply '{rail_net}' via GPIO '{sig_net}'"
        elif len(ics) > 1:
            ic_refs = ", ".join(sorted(fp.reference for fp in ics))
            return not_checked(
                f"driving net '{sig_net}' connects to multiple ICs ({ic_refs})",
                resistor_ref=r_ref,
                mid_net=mid_net,
            )
        else:
            return not_checked(
                f"unknown supply voltage for net '{sig_net}': no populated source-capable pin",
                resistor_ref=r_ref,
                mid_net=mid_net,
            )
    elif v_res is not None or v_led is not None:
        known_net = end_res if v_res is not None else end_led
        known_src = src_res if v_res is not None else src_led
        sink_net = end_led if v_res is not None else end_res
        peers = [
            fp
            for fp in net_index.get(sink_net, ())
            if fp.reference not in (ref, r_ref) and not _is_probe_or_mechanical(fp)
        ]
        sinks = [
            fp
            for fp in peers
            if _can_drive(fp, sink_net, sink=True) and _has_ground_connection(fp, voltage)
        ]
        off_sinks = [
            fp
            for fp in sinks
            if _is_transistor_footprint(fp) and not _has_forward_control(fp, net_index, voltage)
        ]
        if off_sinks:
            sinks = [fp for fp in sinks if fp not in off_sinks]
            if not sinks:
                return not_checked(
                    f"transistor {off_sinks[0].reference} control has no resolved forward drive",
                    resistor_ref=r_ref,
                    mid_net=mid_net,
                )
        if sinks:
            sink_ref = sinks[0].reference
            if v_res is None:
                v_res = 0.0
            else:
                v_led = 0.0
            supply_net = known_net
            supply_source = f"{known_src}, sunk by {sink_ref} on '{sink_net}'"
        else:
            return not_checked(
                f"return path on net '{sink_net}' could not be resolved (no populated sink-capable pin with a ground return)",
                resistor_ref=r_ref,
                mid_net=mid_net,
            )
    else:
        return not_checked(
            f"unknown supply voltage for nets '{end_res}' and '{end_led}'",
            resistor_ref=r_ref,
            mid_net=mid_net,
        )

    assert v_res is not None and v_led is not None
    v_supply = v_res - v_led if resistor_on_anode else v_led - v_res
    # Only the voltage map measures a junction. "3V3_LED" names the rail that
    # feeds the resistor, not the voltage across the LED.
    if mid_net in config.net_voltages or mid_net in config.net_voltage_ranges:
        mid_voltage, mid_source = voltage(mid_net)
        if mid_voltage is not None:
            vf_v = mid_voltage - v_led if resistor_on_anode else v_led - mid_voltage
            vf_source = mid_source or "mapped junction"
    target_ma = override.target_ma if override.target_ma is not None else config.target_ma
    tolerance = override.tolerance if override.tolerance is not None else config.tolerance

    if v_supply <= vf_v or vf_v <= 0:
        current_ma = 0.0
        p_r_mw = 0.0
        p_led_mw = 0.0
        suggested_e24: float | None = None
    else:
        current_a = (v_supply - vf_v) / r_ohms
        current_ma = current_a * 1000.0
        p_r_mw = (current_a * current_a) * r_ohms * 1000.0
        p_led_mw = vf_v * current_ma
        ideal_r = (v_supply - vf_v) / (target_ma / 1000.0)
        suggested_e24 = nearest_e24(ideal_r)

    low_ma = max(0.0, target_ma * (1.0 - tolerance))
    high_ma = target_ma * (1.0 + tolerance)
    in_band = (low_ma - 1e-9 <= current_ma <= high_ma + 1e-9) and 0 < vf_v < v_supply

    return LedEvaluation(
        reference=ref,
        status="overridden" if override.bright else ("ok" if in_band else "warning"),
        reason="bright override" if override.bright else None,
        resistor_ref=r_ref,
        resistance_ohms=r_ohms,
        supply_net=supply_net,
        supply_voltage_v=v_supply,
        supply_source=supply_source,
        vf_v=vf_v,
        vf_source=vf_source,
        current_ma=current_ma,
        target_ma=target_ma,
        tolerance=tolerance,
        power_resistor_mw=p_r_mw,
        power_led_mw=p_led_mw,
        suggested_e24_ohms=suggested_e24,
        location=led_fp.position,
        layer=led_fp.layer,
        mid_net=mid_net,
        led_nets=tuple(led_nets),
    )


def evaluate_led_drive_currents(
    pcb: PCB,
    config: LedDriveCurrentConfig | None = None,
) -> list[LedEvaluation]:
    """Evaluate every populated LED on ``pcb`` in deterministic reference order."""
    cfg = config if config is not None else LedDriveCurrentConfig()
    net_index = _build_net_index(pcb)
    leds = sorted(
        (fp for fp in pcb.footprints if is_led_footprint(fp)),
        key=lambda fp: fp.reference,
    )
    return [_evaluate_single_led(led, net_index, cfg) for led in leds]


def _format_warning_message(ev: LedEvaluation) -> str:
    assert ev.current_ma is not None
    assert ev.target_ma is not None
    assert ev.tolerance is not None
    assert ev.supply_voltage_v is not None
    assert ev.vf_v is not None
    assert ev.resistance_ohms is not None

    low_ma = max(0.0, ev.target_ma * (1.0 - ev.tolerance))
    high_ma = ev.target_ma * (1.0 + ev.tolerance)
    tol_pct = ev.tolerance * 100.0
    band_str = f"±{tol_pct:g}%, {low_ma:g}–{high_ma:g} mA"
    r_str = format_resistance(ev.resistance_ohms)
    supply_desc = ev.supply_source or (f"net '{ev.supply_net}'" if ev.supply_net else "supply")

    if ev.supply_voltage_v <= ev.vf_v:
        return (
            f"LED {ev.reference} drive current 0.00 mA is below target {ev.target_ma:g} mA "
            f"({band_str}): Vsupply={ev.supply_voltage_v:g} V ({supply_desc}) <= "
            f"Vf={ev.vf_v:.1f} V ({ev.vf_source}), LED will not light "
            f"(R={r_str}, {ev.resistor_ref})"
        )

    direction = "exceeds" if ev.current_ma > high_ma else "is below"
    suggestion = ""
    if ev.suggested_e24_ohms is not None:
        sugg_ma = (ev.supply_voltage_v - ev.vf_v) / ev.suggested_e24_ohms * 1000.0
        suggestion = (
            f"; suggest {format_resistance(ev.suggested_e24_ohms)} (E24) for ~{sugg_ma:.2f} mA"
        )

    p_r = ev.power_resistor_mw or 0.0
    p_led = ev.power_led_mw or 0.0
    return (
        f"LED {ev.reference} drive current {ev.current_ma:.2f} mA {direction} target "
        f"{ev.target_ma:g} mA ({band_str}): Vsupply={ev.supply_voltage_v:g} V ({supply_desc}), "
        f"Vf={ev.vf_v:.1f} V ({ev.vf_source}), R={r_str} ({ev.resistor_ref}), "
        f"P_R={p_r:.2f} mW, P_LED={p_led:.2f} mW{suggestion}"
    )


class LedDriveCurrentRule(DRCRule):
    """Check indicator LED drive current against a configurable target.

    Rule IDs generated:
        - ``led_drive_current``: LED forward current falls outside the target
          band (default severity: ``warning``).
        - ``led_drive_current_unchecked``: LED current path could not be
          resolved (severity: ``info``; always lists "not checked" and reason).
    """

    rule_id = LED_DRIVE_CURRENT_RULE_ID
    name = "LED Drive Current"
    description = (
        "Checks indicator LED forward current against a configurable target "
        "and reports LEDs whose current path cannot be resolved"
    )

    def __init__(
        self,
        *,
        config: LedDriveCurrentConfig | None = None,
        target_ma: float | None = None,
        tolerance: float | None = None,
        net_voltages: Mapping[str, float] | None = None,
        net_voltage_ranges: Mapping[str, tuple[float, float]] | None = None,
        overrides: Mapping[str, LedOverride] | None = None,
        severity: str | None = None,
    ) -> None:
        base = config if config is not None else LedDriveCurrentConfig()
        self.config = LedDriveCurrentConfig(
            target_ma=base.target_ma if target_ma is None else target_ma,
            tolerance=base.tolerance if tolerance is None else tolerance,
            net_voltages=base.net_voltages if net_voltages is None else dict(net_voltages),
            net_voltage_ranges=(
                base.net_voltage_ranges if net_voltage_ranges is None else dict(net_voltage_ranges)
            ),
            overrides=base.overrides if overrides is None else dict(overrides),
            severity=base.severity if severity is None else severity,
            junction_nets=base.junction_nets,
        )
        self.evaluations: list[LedEvaluation] = []

    def check(
        self,
        pcb: PCB,
        design_rules: DesignRules | None = None,
    ) -> DRCResults:
        """Evaluate every populated LED on ``pcb`` and emit findings."""
        del design_rules
        results = DRCResults()
        results.rules_checked = 1

        self.evaluations = evaluate_led_drive_currents(pcb, self.config)
        for ev in self.evaluations:
            if ev.status == "warning":
                items = (ev.reference, ev.resistor_ref) if ev.resistor_ref else (ev.reference,)
                nets = tuple(sorted({n for n in (ev.supply_net, ev.mid_net) if n}))
                results.add(
                    DRCViolation(
                        rule_id=LED_DRIVE_CURRENT_RULE_ID,
                        severity=self.config.severity,
                        message=_format_warning_message(ev),
                        location=ev.location,
                        layer=ev.layer,
                        actual_value=round(ev.current_ma, 3) if ev.current_ma is not None else None,
                        required_value=ev.target_ma,
                        items=items,
                        nets=nets,
                    )
                )
            elif ev.status == "not_checked":
                items = (ev.reference, ev.resistor_ref) if ev.resistor_ref else (ev.reference,)
                nets = tuple(sorted(n for n in ev.led_nets if n))
                results.add(
                    DRCViolation(
                        rule_id=LED_DRIVE_CURRENT_UNCHECKED_RULE_ID,
                        severity="info",
                        message=f"LED {ev.reference} not checked: {ev.reason}",
                        location=ev.location,
                        layer=ev.layer,
                        items=items,
                        nets=nets,
                    )
                )

        return results
