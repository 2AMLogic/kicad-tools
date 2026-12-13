"""
Configuration file support for kicad-tools.

Provides hierarchical configuration loading from:
1. Project config: .kicad-tools.toml or kicad-tools.toml in project root
2. User config: ~/.config/kicad-tools/config.toml

CLI arguments override config file values, and project config overrides user config.
"""

import json
import math
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None  # type: ignore[assignment]

# Config file names to search for in project directories
CONFIG_FILENAMES = [".kicad-tools.toml", "kicad-tools.toml"]

# User-level config path
USER_CONFIG_PATH = Path.home() / ".config" / "kicad-tools" / "config.toml"

# All known config keys for validation
KNOWN_KEYS = {
    "defaults": {"format", "manufacturer", "verbose", "quiet"},
    "display": {"units", "precision_mm", "precision_mils"},
    "drc": {"strict", "layers", "filters"},
    "erc": {"filters"},
    "export": {"output_dir", "include_dnp"},
    "route": {
        "strategy",
        "grid_resolution",
        "trace_width",
        "clearance",
        "via_drill",
        "via_diameter",
        "cache_enabled",
        "cache_dir",
        "cache_max_size_mb",
        "cache_ttl_days",
    },
    "parts": {"cache_dir", "cache_ttl_days"},
    "footprint_validation": {
        "kicad_library_path",
        "tolerance_mm",
        "library_mappings",
    },
    "footprint_selection": {
        "profile",
        "capacitor",
        "resistor",
        "inductor",
    },
    "readiness": {"output_root", "hv_state"},
    "led": {"target_ma", "tolerance", "net_voltages", "junction_nets", "overrides", "voltage_map"},
}


@dataclass
class DefaultsConfig:
    """Default options for CLI commands."""

    format: str = "table"
    manufacturer: str | None = None
    verbose: bool = False
    quiet: bool = False


@dataclass
class DisplayConfig:
    """Display configuration for CLI output."""

    # Unit system for output: "mm" or "mils"
    units: str = "mm"
    # Decimal precision for mm values
    precision_mm: int = 3
    # Decimal precision for mils values
    precision_mils: int = 1


@dataclass
class DrcConfig:
    """DRC-specific configuration."""

    strict: bool = False
    layers: int = 2


@dataclass
class ExportConfig:
    """Export-specific configuration."""

    output_dir: str = "./manufacturing"
    include_dnp: bool = False


@dataclass
class RouteConfig:
    """Routing configuration."""

    strategy: str = "negotiated"
    grid_strategy: str = "adaptive"  # "adaptive" or "uniform"
    grid_resolution: float = 0.1
    trace_width: float = 0.2
    clearance: float = 0.2
    via_drill: float = 0.3
    via_diameter: float = 0.6
    # Routing cache configuration
    cache_enabled: bool = True
    cache_dir: str = "~/.cache/kicad-tools/routing"
    cache_max_size_mb: int = 500
    cache_ttl_days: int = 30


@dataclass
class PartsConfig:
    """Parts lookup configuration."""

    cache_dir: str = "~/.cache/kicad-tools/lcsc"
    cache_ttl_days: int = 7


@dataclass
class FootprintValidationConfig:
    """Footprint validation configuration."""

    kicad_library_path: str | None = None
    tolerance_mm: float = 0.05
    library_mappings: dict[str, str] = field(default_factory=dict)


@dataclass
class FootprintSelectionConfig:
    """Footprint selection configuration for passive components."""

    # Profile name: "default", "machine", "hand_solder", "compact"
    profile: str = "default"
    # Custom capacitor rules: {"0-100nF": "Capacitor_SMD:C_0402_1005Metric", ...}
    capacitor: dict[str, str] = field(default_factory=dict)
    # Custom resistor rules: {"0-10k": "Resistor_SMD:R_0402_1005Metric", ...}
    resistor: dict[str, str] = field(default_factory=dict)
    # Custom inductor rules: {"0-1uH": "Inductor_SMD:L_0603_1608Metric", ...}
    inductor: dict[str, str] = field(default_factory=dict)


@dataclass
class ReadinessConfig:
    """Manufacturing-readiness producer configuration (Issue #10106).

    ``output_root`` is the project-relative directory (for example
    ``"output"``) where ``kct readiness`` publishes the bundle, receipts and
    evidence for projects whose editable board lives in a sibling directory
    (``kicad/``).  Only a project-local TOML declaration authorizes a sibling
    destination; the user-wide config never does.
    """

    output_root: str | None = None


@dataclass(frozen=True)
class DeclaredHvState:
    """One ``[[readiness.hv_state]]`` entry (Issue #10782).

    A named operating or installation state (``negative_ref`` /
    ``positive_ref``) bound to the voltage map it is reviewed under.
    ``voltage_map`` is resolved against the declaring TOML's directory.
    """

    name: str
    voltage_map: Path


@dataclass
class LedOverrideConfig:
    """Per-reference override under ``[led.overrides.<REF>]`` (Issue #11680)."""

    bright: bool = False
    target_ma: float | None = None
    tolerance: float | None = None
    vf: float | None = None


@dataclass
class LedConfig:
    """LED drive-current check configuration under ``[led]`` (Issue #11680)."""

    target_ma: float = 1.0
    tolerance: float = 0.5
    net_voltages: dict[str, float] = field(default_factory=dict)
    net_voltage_ranges: dict[str, tuple[float, float]] = field(default_factory=dict)
    overrides: dict[str, LedOverrideConfig] = field(default_factory=dict)
    voltage_map: str | None = None
    junction_nets: frozenset[str] = field(default_factory=frozenset)


@dataclass
class Config:
    """Merged configuration from all sources."""

    defaults: DefaultsConfig = field(default_factory=DefaultsConfig)
    display: DisplayConfig = field(default_factory=DisplayConfig)
    drc: DrcConfig = field(default_factory=DrcConfig)
    export: ExportConfig = field(default_factory=ExportConfig)
    route: RouteConfig = field(default_factory=RouteConfig)
    parts: PartsConfig = field(default_factory=PartsConfig)
    footprint_validation: FootprintValidationConfig = field(
        default_factory=FootprintValidationConfig
    )
    footprint_selection: FootprintSelectionConfig = field(default_factory=FootprintSelectionConfig)
    readiness: ReadinessConfig = field(default_factory=ReadinessConfig)
    led: LedConfig = field(default_factory=LedConfig)

    # Track which file each setting came from (for --show)
    _sources: dict = field(default_factory=dict, repr=False)

    @classmethod
    def load(cls, start_dir: Path | None = None) -> "Config":
        """
        Load configuration with precedence: project > user > defaults.

        Args:
            start_dir: Directory to start searching from (default: current directory)

        Returns:
            Merged configuration object
        """
        if start_dir is None:
            start_dir = Path.cwd()

        config = cls()
        sources: dict[str, str] = {}

        # Load user config first (lower precedence)
        if USER_CONFIG_PATH.exists():
            user_data = _load_toml_file(USER_CONFIG_PATH)
            if user_data:
                _merge_config(config, user_data, str(USER_CONFIG_PATH), sources)

        # Load project config (higher precedence)
        project_config = _find_project_config(start_dir)
        if project_config:
            project_data = _load_toml_file(project_config)
            if project_data:
                _merge_config(config, project_data, str(project_config), sources)

        config._sources = sources
        return config

    def get_source(self, key: str) -> str:
        """Get the source file for a config key."""
        return self._sources.get(key, "default")


class ConfigError(Exception):
    """Configuration-related errors."""

    pass


def _find_project_config(start_dir: Path) -> Path | None:
    """
    Find project config by walking up the directory tree.

    Stops at .git directory or filesystem root.

    Args:
        start_dir: Directory to start searching from

    Returns:
        Path to config file if found, None otherwise
    """
    current = start_dir.resolve()

    while True:
        # Check for config files in current directory
        for filename in CONFIG_FILENAMES:
            config_path = current / filename
            if config_path.is_file():
                return config_path

        # Stop at .git directory (project root)
        if (current / ".git").exists():
            break

        # Stop at filesystem root
        parent = current.parent
        if parent == current:
            break
        current = parent

    return None


def _load_toml_file(path: Path) -> dict[str, Any] | None:
    """
    Load a TOML file safely.

    Args:
        path: Path to TOML file

    Returns:
        Parsed TOML data or None on error

    Raises:
        ConfigError: If TOML is invalid
    """
    if tomllib is None:
        warnings.warn(
            "tomli package not installed. Config file support requires 'pip install tomli' for Python < 3.11.",
            stacklevel=2,
        )
        return None

    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"Invalid TOML in {path}: {e}") from e
    except OSError as e:
        raise ConfigError(f"Cannot read config file {path}: {e}") from e


def _merge_config(
    config: Config, data: dict[str, Any], source: str, sources: dict[str, str]
) -> None:
    """
    Merge loaded config data into Config object.

    Args:
        config: Config object to update
        data: Raw config data from TOML
        source: Source file path (for tracking)
        sources: Dict to update with source info
    """
    # Warn about unknown top-level keys
    for key in data:
        if key not in KNOWN_KEYS:
            warnings.warn(f"Unknown config key '{key}' in {source}", stacklevel=3)

    # Merge defaults section
    if "defaults" in data:
        defaults_data = data["defaults"]
        _warn_unknown_keys(defaults_data, KNOWN_KEYS["defaults"], "defaults", source)

        if "format" in defaults_data:
            config.defaults.format = defaults_data["format"]
            sources["defaults.format"] = source
        if "manufacturer" in defaults_data:
            config.defaults.manufacturer = defaults_data["manufacturer"]
            sources["defaults.manufacturer"] = source
        if "verbose" in defaults_data:
            config.defaults.verbose = defaults_data["verbose"]
            sources["defaults.verbose"] = source
        if "quiet" in defaults_data:
            config.defaults.quiet = defaults_data["quiet"]
            sources["defaults.quiet"] = source

    # Merge display section
    if "display" in data:
        display_data = data["display"]
        _warn_unknown_keys(display_data, KNOWN_KEYS["display"], "display", source)

        if "units" in display_data:
            config.display.units = display_data["units"]
            sources["display.units"] = source
        if "precision_mm" in display_data:
            config.display.precision_mm = display_data["precision_mm"]
            sources["display.precision_mm"] = source
        if "precision_mils" in display_data:
            config.display.precision_mils = display_data["precision_mils"]
            sources["display.precision_mils"] = source

    # Merge drc section
    if "drc" in data:
        drc_data = data["drc"]
        _warn_unknown_keys(drc_data, KNOWN_KEYS["drc"], "drc", source)

        if "strict" in drc_data:
            config.drc.strict = drc_data["strict"]
            sources["drc.strict"] = source
        if "layers" in drc_data:
            config.drc.layers = drc_data["layers"]
            sources["drc.layers"] = source

    # Merge export section
    if "export" in data:
        export_data = data["export"]
        _warn_unknown_keys(export_data, KNOWN_KEYS["export"], "export", source)

        if "output_dir" in export_data:
            config.export.output_dir = export_data["output_dir"]
            sources["export.output_dir"] = source
        if "include_dnp" in export_data:
            config.export.include_dnp = export_data["include_dnp"]
            sources["export.include_dnp"] = source

    # Merge route section
    if "route" in data:
        route_data = data["route"]
        _warn_unknown_keys(route_data, KNOWN_KEYS["route"], "route", source)

        if "strategy" in route_data:
            config.route.strategy = route_data["strategy"]
            sources["route.strategy"] = source
        if "grid_resolution" in route_data:
            config.route.grid_resolution = route_data["grid_resolution"]
            sources["route.grid_resolution"] = source
        if "trace_width" in route_data:
            config.route.trace_width = route_data["trace_width"]
            sources["route.trace_width"] = source
        if "clearance" in route_data:
            config.route.clearance = route_data["clearance"]
            sources["route.clearance"] = source
        if "via_drill" in route_data:
            config.route.via_drill = route_data["via_drill"]
            sources["route.via_drill"] = source
        if "via_diameter" in route_data:
            config.route.via_diameter = route_data["via_diameter"]
            sources["route.via_diameter"] = source

    # Merge parts section
    if "parts" in data:
        parts_data = data["parts"]
        _warn_unknown_keys(parts_data, KNOWN_KEYS["parts"], "parts", source)

        if "cache_dir" in parts_data:
            config.parts.cache_dir = parts_data["cache_dir"]
            sources["parts.cache_dir"] = source
        if "cache_ttl_days" in parts_data:
            config.parts.cache_ttl_days = parts_data["cache_ttl_days"]
            sources["parts.cache_ttl_days"] = source

    # Merge footprint_validation section
    if "footprint_validation" in data:
        fpv_data = data["footprint_validation"]
        _warn_unknown_keys(
            fpv_data, KNOWN_KEYS["footprint_validation"], "footprint_validation", source
        )

        if "kicad_library_path" in fpv_data:
            config.footprint_validation.kicad_library_path = fpv_data["kicad_library_path"]
            sources["footprint_validation.kicad_library_path"] = source
        if "tolerance_mm" in fpv_data:
            config.footprint_validation.tolerance_mm = fpv_data["tolerance_mm"]
            sources["footprint_validation.tolerance_mm"] = source
        if "library_mappings" in fpv_data:
            config.footprint_validation.library_mappings = fpv_data["library_mappings"]
            sources["footprint_validation.library_mappings"] = source

    # Merge footprint_selection section
    if "footprint_selection" in data:
        fps_data = data["footprint_selection"]
        _warn_unknown_keys(
            fps_data, KNOWN_KEYS["footprint_selection"], "footprint_selection", source
        )

        if "profile" in fps_data:
            config.footprint_selection.profile = fps_data["profile"]
            sources["footprint_selection.profile"] = source
        if "capacitor" in fps_data:
            config.footprint_selection.capacitor = fps_data["capacitor"]
            sources["footprint_selection.capacitor"] = source
        if "resistor" in fps_data:
            config.footprint_selection.resistor = fps_data["resistor"]
            sources["footprint_selection.resistor"] = source
        if "inductor" in fps_data:
            config.footprint_selection.inductor = fps_data["inductor"]
            sources["footprint_selection.inductor"] = source

    # Merge readiness section
    if "readiness" in data:
        readiness_data = data["readiness"]
        _warn_unknown_keys(readiness_data, KNOWN_KEYS["readiness"], "readiness", source)

        if "output_root" in readiness_data:
            config.readiness.output_root = readiness_data["output_root"]
            sources["readiness.output_root"] = source

    if "led" in data:
        led_data = data["led"]
        if isinstance(led_data, dict):
            _warn_unknown_keys(led_data, KNOWN_KEYS["led"], "led", source)
            if "target_ma" in led_data:
                config.led.target_ma = _led_number(led_data["target_ma"], "led.target_ma", source)
                sources["led.target_ma"] = source
            if "tolerance" in led_data:
                config.led.tolerance = _led_number(led_data["tolerance"], "led.tolerance", source)
                sources["led.tolerance"] = source
            if "voltage_map" in led_data:
                config.led.voltage_map = led_data["voltage_map"]
                sources["led.voltage_map"] = source
            if "junction_nets" in led_data:
                config.led.junction_nets = _parse_led_junction_nets(
                    led_data["junction_nets"], source
                )
                sources["led.junction_nets"] = source
            if "net_voltages" in led_data and isinstance(led_data["net_voltages"], dict):
                for net, volts in led_data["net_voltages"].items():
                    config.led.net_voltages[str(net)] = _led_number(
                        volts, f"led.net_voltages.{net}", source
                    )
                sources["led.net_voltages"] = source
            if "overrides" in led_data and isinstance(led_data["overrides"], dict):
                for ref, ov_raw in led_data["overrides"].items():
                    if isinstance(ov_raw, dict):
                        numbers = {
                            key: _led_number(ov_raw[key], f"led.overrides.{ref}.{key}", source)
                            for key in ("target_ma", "tolerance", "vf")
                            if key in ov_raw
                        }
                        config.led.overrides[str(ref)] = LedOverrideConfig(
                            bright=bool(ov_raw.get("bright", False)),
                            target_ma=numbers.get("target_ma"),
                            tolerance=numbers.get("tolerance"),
                            vf=numbers.get("vf"),
                        )
                sources["led.overrides"] = source


def _warn_unknown_keys(data: dict[str, Any], known: set[str], section: str, source: str) -> None:
    """Warn about unknown keys in a config section."""
    for key in data:
        if key not in known:
            warnings.warn(f"Unknown config key '{section}.{key}' in {source}", stacklevel=4)


def find_readiness_output_root(start_dir: Path) -> tuple[Path, Path] | None:
    """Resolve a project-local ``[readiness] output_root`` declaration (Issue #10106).

    Discovery starts at *start_dir* (the selected PCB's directory) and uses the
    project TOML lookup (:func:`_find_project_config`), so a declaration is
    always project-local — the user-wide config never authorizes one.  The
    value is resolved against the declaring TOML's directory, following
    symlinks so a root that escapes the project is visible to the caller.

    Returns ``(resolved_output_root, declaring_toml)``, or ``None`` when the
    project declares no ``[readiness] output_root``.  Raises
    :class:`ConfigError` for a malformed or non-relative value.
    """
    config_path = _find_project_config(start_dir)
    if config_path is None:
        return None
    data = _load_toml_file(config_path) or {}
    section = data.get("readiness")
    if not isinstance(section, dict) or "output_root" not in section:
        return None
    raw = section["output_root"]
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(
            f"[readiness] output_root in {config_path} must be a non-empty relative path"
        )
    declared = Path(raw.strip())
    if declared.is_absolute() or ".." in declared.parts:
        raise ConfigError(
            f"[readiness] output_root in {config_path} must be a relative path inside the "
            f"project; got {raw!r}"
        )
    project_dir = config_path.parent.resolve()
    return (project_dir / declared).resolve(), config_path


def find_readiness_hv_states(start_dir: Path) -> tuple[list[DeclaredHvState], Path] | None:
    """Resolve the project-local ``[[readiness.hv_state]]`` declarations (Issue #10782).

    Discovery follows :func:`find_readiness_output_root`: it starts at
    *start_dir* (the selected PCB's directory) and uses the project TOML
    lookup, so only a project-local file declares installation states.  Each
    ``voltage_map`` is resolved against the declaring TOML's directory and, like
    ``output_root``, must be a relative path that stays inside the project.

    Returns ``(states, declaring_toml)`` in declaration order -- the order is
    recorded, never sorted, so the receipt lists states as declared -- or
    ``None`` when the project declares none.  Raises :class:`ConfigError` for a
    malformed entry or a repeated name.
    """
    config_path = _find_project_config(start_dir)
    if config_path is None:
        return None
    data = _load_toml_file(config_path) or {}
    section = data.get("readiness")
    if not isinstance(section, dict) or "hv_state" not in section:
        return None
    entries = section["hv_state"]
    if not isinstance(entries, list) or not entries:
        raise ConfigError(
            f"[readiness] hv_state in {config_path} must be a non-empty array of tables"
        )
    project_dir = config_path.parent.resolve()
    states: list[DeclaredHvState] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"[readiness] hv_state #{index + 1} in {config_path}"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be a table with 'name' and 'voltage_map'")
        unknown = sorted(set(entry) - {"name", "voltage_map"})
        if unknown:
            raise ConfigError(f"{where} has unknown key(s): {', '.join(unknown)}")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{where} needs a non-empty 'name'")
        name = name.strip()
        if name in seen:
            raise ConfigError(f"{where} repeats the state name {name!r}")
        seen.add(name)
        raw = entry.get("voltage_map")
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigError(f"{where} ({name}) needs a non-empty relative 'voltage_map' path")
        declared = Path(raw.strip())
        resolved = (project_dir / declared).resolve()
        if (
            declared.is_absolute()
            or ".." in declared.parts
            or not resolved.is_relative_to(project_dir)
        ):
            raise ConfigError(
                f"{where} ({name}) voltage_map must be a relative path inside the "
                f"project; got {raw!r}"
            )
        states.append(DeclaredHvState(name=name, voltage_map=resolved))
    return states, config_path


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # A TOML integer can exceed the range of a float.
        return False


def _led_number(value: Any, key: str, source: str) -> float:
    if not _is_finite_number(value):
        raise ConfigError(f"'{key}' in {source} must be a finite number")
    return float(value)


def _load_led_voltage_map_file(
    path: Path,
) -> tuple[dict[str, float], dict[str, tuple[float, float]]]:
    """Load an LED voltage map, preserving ``{"min","max"}`` intervals.

    Returns ``(voltages, ranges)``: ``voltages`` holds one representative
    potential per net (the larger magnitude endpoint for a range) and
    ``ranges`` the ``(lo, hi)`` interval of every swinging net so the rule can
    check each corner.  Malformed entries raise :class:`ConfigError` naming
    the net, using the same parser as the creepage voltage map.
    """
    from kicad_tools.creepage.engine import voltage_map_from_dict

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read LED voltage_map {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"LED voltage_map {path} must be a JSON object")
    try:
        intervals, _edge = voltage_map_from_dict(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid LED voltage_map {path}: {exc}") from exc
    voltages: dict[str, float] = {}
    ranges: dict[str, tuple[float, float]] = {}
    for net, iv in intervals.items():
        lo, hi = float(iv.lo), float(iv.hi)
        voltages[net] = hi if abs(hi) >= abs(lo) else lo
        if lo != hi:
            ranges[net] = (lo, hi)
    return voltages, ranges


def _parse_led_junction_nets(value: object, source: str | Path) -> frozenset[str]:
    if not isinstance(value, list) or any(
        not isinstance(net, str) or not net.strip() for net in value
    ):
        raise ConfigError(
            f"[led] junction_nets in {source} must be an array of non-empty net names"
        )
    return frozenset(value)


def find_led_config(start_dir: Path) -> tuple[LedConfig, Path] | None:
    """Resolve project-local ``[led]`` settings from ``.kicad-tools.toml`` (Issue #11680).

    Discovery starts at *start_dir* (typically the PCB directory) and reads only
    a project-local config file (never user-wide config) so check verdicts
    stay host-independent. Returns ``(LedConfig, declaring_toml)`` or ``None``
    when no ``[led]`` section is declared.
    """
    config_path = _find_project_config(start_dir)
    if config_path is None:
        return None
    data = _load_toml_file(config_path) or {}
    section = data.get("led")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ConfigError(f"[led] in {config_path} must be a table")
    unknown = sorted(set(section) - KNOWN_KEYS["led"])
    if unknown:
        raise ConfigError(f"[led] in {config_path} has unknown key(s): {', '.join(unknown)}")

    target_ma = 1.0
    if "target_ma" in section:
        raw_target = section["target_ma"]
        if not _is_finite_number(raw_target) or float(raw_target) <= 0:
            raise ConfigError(
                f"[led] target_ma in {config_path} must be a positive number; got {raw_target!r}"
            )
        target_ma = float(raw_target)

    tolerance = 0.5
    if "tolerance" in section:
        raw_tol = section["tolerance"]
        if not _is_finite_number(raw_tol) or float(raw_tol) < 0:
            raise ConfigError(
                f"[led] tolerance in {config_path} must be a non-negative number; got {raw_tol!r}"
            )
        tolerance = float(raw_tol)

    project_dir = config_path.parent.resolve()
    net_voltages: dict[str, float] = {}
    net_voltage_ranges: dict[str, tuple[float, float]] = {}
    voltage_map_rel: str | None = None
    if "voltage_map" in section:
        raw_vmap = section["voltage_map"]
        if not isinstance(raw_vmap, str) or not raw_vmap.strip():
            raise ConfigError(
                f"[led] voltage_map in {config_path} must be a non-empty relative path"
            )
        declared = Path(raw_vmap.strip())
        resolved = (project_dir / declared).resolve()
        if (
            declared.is_absolute()
            or ".." in declared.parts
            or not resolved.is_relative_to(project_dir)
        ):
            raise ConfigError(
                f"[led] voltage_map in {config_path} must be a relative path inside the "
                f"project; got {raw_vmap!r}"
            )
        voltage_map_rel = raw_vmap.strip()
        map_voltages, map_ranges = _load_led_voltage_map_file(resolved)
        net_voltages.update(map_voltages)
        net_voltage_ranges.update(map_ranges)

    if "net_voltages" in section:
        raw_nv = section["net_voltages"]
        if not isinstance(raw_nv, dict):
            raise ConfigError(f"[led.net_voltages] in {config_path} must be a table")
        for net, val in raw_nv.items():
            if not _is_finite_number(val):
                raise ConfigError(
                    f"[led.net_voltages] entry {net!r} in {config_path} must be a finite number; "
                    f"got {val!r}"
                )
            net_voltages[str(net)] = float(val)
            net_voltage_ranges.pop(str(net), None)  # explicit scalar wins

    junction_nets = _parse_led_junction_nets(section.get("junction_nets", []), config_path)
    missing = junction_nets.difference(net_voltages, net_voltage_ranges)
    if missing:
        raise ConfigError(
            f"[led] junction_nets in {config_path} has no mapped voltage for: "
            + ", ".join(sorted(missing))
        )

    overrides: dict[str, LedOverrideConfig] = {}
    if "overrides" in section:
        raw_ov_map = section["overrides"]
        if not isinstance(raw_ov_map, dict):
            raise ConfigError(f"[led.overrides] in {config_path} must be a table")
        allowed_ov_keys = {"bright", "target_ma", "tolerance", "vf"}
        for ref, entry in raw_ov_map.items():
            if not isinstance(entry, dict):
                raise ConfigError(f"[led.overrides.{ref}] in {config_path} must be a table")
            bad = sorted(set(entry) - allowed_ov_keys)
            if bad:
                raise ConfigError(
                    f"[led.overrides.{ref}] in {config_path} has unknown key(s): {', '.join(bad)}"
                )
            bright = entry.get("bright", False)
            if not isinstance(bright, bool):
                raise ConfigError(
                    f"[led.overrides.{ref}].bright in {config_path} must be a boolean"
                )
            ov_target: float | None = None
            if "target_ma" in entry:
                if not _is_finite_number(entry["target_ma"]) or float(entry["target_ma"]) <= 0:
                    raise ConfigError(
                        f"[led.overrides.{ref}].target_ma in {config_path} must be a positive number"
                    )
                ov_target = float(entry["target_ma"])
            ov_tol: float | None = None
            if "tolerance" in entry:
                if not _is_finite_number(entry["tolerance"]) or float(entry["tolerance"]) < 0:
                    raise ConfigError(
                        f"[led.overrides.{ref}].tolerance in {config_path} must be a non-negative number"
                    )
                ov_tol = float(entry["tolerance"])
            ov_vf: float | None = None
            if "vf" in entry:
                if not _is_finite_number(entry["vf"]) or float(entry["vf"]) <= 0:
                    raise ConfigError(
                        f"[led.overrides.{ref}].vf in {config_path} must be a positive number"
                    )
                ov_vf = float(entry["vf"])
            overrides[str(ref)] = LedOverrideConfig(
                bright=bright,
                target_ma=ov_target,
                tolerance=ov_tol,
                vf=ov_vf,
            )

    return (
        LedConfig(
            target_ma=target_ma,
            tolerance=tolerance,
            net_voltages=net_voltages,
            net_voltage_ranges=net_voltage_ranges,
            overrides=overrides,
            voltage_map=voltage_map_rel,
            junction_nets=junction_nets,
        ),
        config_path,
    )


def generate_template() -> str:
    """
    Generate a template config file with all options documented.

    Returns:
        Template TOML string
    """
    return """# kicad-tools configuration file
# Place as .kicad-tools.toml in project root or ~/.config/kicad-tools/config.toml for user defaults

[defaults]
# Output format: table, json, csv
# format = "table"

# Default manufacturer for DRC checks: jlcpcb, pcbway, oshpark, seeed
# manufacturer = "jlcpcb"

# Enable verbose output by default
# verbose = false

# Enable quiet mode by default
# quiet = false

[display]
# Unit system for output: "mm" or "mils"
# units = "mm"

# Decimal precision for mm values (default: 3)
# precision_mm = 3

# Decimal precision for mils values (default: 1)
# precision_mils = 1

[drc]
# Use strict DRC checking
# strict = false

# Default number of PCB layers
# layers = 2

[export]
# Default output directory for exports
# output_dir = "./manufacturing"

# Include DNP (Do Not Populate) components in exports
# include_dnp = false

[route]
# Routing strategy: basic, negotiated, monte-carlo
# strategy = "negotiated"

# Grid resolution in mm
# grid_resolution = 0.1

# Default trace width in mm
# trace_width = 0.2

# Default clearance in mm
# clearance = 0.2

# Via drill size in mm
# via_drill = 0.3

# Via diameter in mm
# via_diameter = 0.6

[parts]
# Cache directory for LCSC parts data
# cache_dir = "~/.cache/kicad-tools/lcsc"

# Cache TTL in days
# cache_ttl_days = 7

[footprint_validation]
# Path to KiCad standard footprint library (auto-detected if not set)
# kicad_library_path = "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints"

# Tolerance for dimension comparison in mm
# tolerance_mm = 0.05

# Custom mappings from footprint names to library directories
# Useful for non-standard naming conventions
# [footprint_validation.library_mappings]
# "CustomCap_0402" = "Capacitor_SMD"
# "MyResistor_0603" = "Resistor_SMD"

[footprint_selection]
# Footprint selection profile: "default", "machine", "hand_solder", "compact"
# - default: Balanced profile for general use
# - machine: Optimized for pick & place assembly (smaller packages)
# - hand_solder: Larger packages easier to hand solder
# - compact: Smallest packages that can handle the values
# profile = "default"

# Custom capacitor footprint rules (overrides profile defaults)
# Format: "value_range" = "Footprint:Name"
# [footprint_selection.capacitor]
# "0-100nF" = "Capacitor_SMD:C_0402_1005Metric"
# "100nF-1uF" = "Capacitor_SMD:C_0603_1608Metric"
# "1uF-10uF" = "Capacitor_SMD:C_0805_2012Metric"
# "10uF+" = "Capacitor_SMD:C_1206_3216Metric"

# Custom resistor footprint rules (overrides profile defaults)
# [footprint_selection.resistor]
# "0-10k" = "Resistor_SMD:R_0402_1005Metric"
# "10k+" = "Resistor_SMD:R_0603_1608Metric"

# Custom inductor footprint rules (overrides profile defaults)
# [footprint_selection.inductor]
# "0-10uH" = "Inductor_SMD:L_0603_1608Metric"
# "10uH+" = "Inductor_SMD:L_0805_2012Metric"

[readiness]
# Project-relative directory where `kct readiness` publishes the bundle,
# receipts and evidence (Issue #10106). Declare it when the editable board
# lives in a sibling directory such as kicad/ and the generated release
# belongs beside it (output/manufacturing/, output/readiness.json, ...).
# output_root = "output"

# Named installation states (Issue #10782). A board installed more than once
# is reviewed under one voltage map per state; `kct readiness` records each
# state's own result in one receipt and passes only when every state passes.
# Paths are relative to this file. Declaring states replaces --voltage-map.
# [[readiness.hv_state]]
# name = "negative_ref"
# voltage_map = "hv/vmap_negative.json"
# [[readiness.hv_state]]
# name = "positive_ref"
# voltage_map = "hv/vmap_positive.json"

[led]
# Target indicator LED forward current in mA and relative tolerance band (Issue #11680)
# target_ma = 1.0
# tolerance = 0.5
# Optional relative path to a net-voltage map JSON file
# voltage_map = "voltage_map.json"
# List measured LED-resistor junctions present in the voltage map or net_voltages.
# junction_nets = ["LED_ANODE"]
#
# [led.net_voltages]
# VCC = 3.3
#
# [led.overrides.D1]
# bright = true
# [led.overrides.D2]
# target_ma = 5.0
# vf = 3.0
"""


def get_config_paths() -> dict[str, Path | None]:
    """
    Get paths to config files that would be loaded.

    Returns:
        Dict with 'user' and 'project' keys
    """
    project_config = _find_project_config(Path.cwd())

    return {
        "user": USER_CONFIG_PATH if USER_CONFIG_PATH.exists() else None,
        "project": project_config,
    }
