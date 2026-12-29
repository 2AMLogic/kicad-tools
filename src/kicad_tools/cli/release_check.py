"""Advisory release checks for consumers with a consistent but old pin (#11985).

Only an explicit doctor refresh accesses PyPI. Offline gates can use its
dated result or, independently, suggest checking an old install record.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

_MINOR_GAP = 3
_RECHECK_DAYS = 30
_PROJECT_ARGS = {
    "doctor": "doctor_root",
    "check": "pcb",
    "audit": "audit_project",
    "export": "export_pcb",
    "readiness": "readiness_board",
    "submit-jlcpcb": "board",
    "tapeout-sign-off": "board",
}
_REMEDY = "Review the project pin and rerun validation before manufacturing."


def _series(version: object) -> tuple[int, int] | None:
    # Only stable releases are comparable. In particular 0.0.0.dev is
    # kct's placeholder when installed distribution metadata is missing.
    if isinstance(version, str) and (
        m := re.fullmatch(r"[vV]?([0-9]{1,9})\.([0-9]{1,9})\.[0-9]{1,9}", version)
    ):
        return int(m[1]), int(m[2])
    return None


def _cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "kicad-tools" / "release.json"


def _read(path: Path) -> dict:
    try:
        if path.is_file():
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _install_age(args: argparse.Namespace, installed: str) -> int | None:
    target = getattr(args, _PROJECT_ARGS[args.command], None)
    root = Path(target or ".").resolve()
    if args.command != "doctor" and target:
        root = root.parent
    for directory in (root, *root.parents):
        path = directory / ".kct" / "install-metadata.json"
        if path.is_file():
            data = _read(path)
            if data.get("kct_version") != installed:
                return None
            return (date.today() - date.fromisoformat(data["install_date"])).days
        if args.command == "doctor" or (directory / ".git").exists():
            break
    return None


def _fetch() -> str:
    from urllib.request import urlopen

    with urlopen("https://pypi.org/pypi/kicad-tools/json", timeout=3) as response:
        version = json.loads(response.read(2_000_000))["info"]["version"]
    if not isinstance(version, str) or _series(version) is None:
        raise ValueError("no stable release")
    return version


def _release(refresh: bool) -> tuple[str | None, date | None, str]:
    """Return version, cache date (None for a live response), and any diagnostic."""
    note = ""
    if refresh:
        try:
            version = _fetch()
        except Exception:
            # Network, transport, and decoding failures are all advisory.
            note = "PyPI release check unavailable. "
        else:
            from kicad_tools.core.atomic_write import atomic_write_text

            today = date.today()
            try:
                path = _cache_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    path, json.dumps({"version": version, "checked": today.isoformat()})
                )
            except (OSError, RuntimeError):
                note = "Could not save the release cache. "
            return version, None, note
    try:
        data = _read(_cache_path())
        checked = date.fromisoformat(data["checked"])
        if checked <= date.today() and _series(data.get("version")):
            return data["version"], checked, note
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        pass
    return None, None, note


def advise(args: argparse.Namespace) -> None:
    """Emit at most one diagnostic outside the command's stdout and artifacts."""
    if args.command not in _PROJECT_ARGS:
        return
    refresh = getattr(args, "doctor_check_updates", False)
    quiet = args.global_quiet or getattr(args, "quiet", False)
    if quiet and not refresh:
        return

    import kicad_tools

    installed = kicad_tools.__version__
    version, cached_on, note = _release(refresh)
    if quiet:
        return

    current, latest = _series(installed), _series(version)
    source = f"cached PyPI result from {cached_on}" if cached_on else "PyPI"
    message = ""
    if (
        current
        and latest
        and (
            latest[0] > current[0]
            or (latest[0] == current[0] and latest[1] - current[1] >= _MINOR_GAP)
        )
    ):
        message = f"WARNING: kicad-tools {installed} is behind {version} ({source}). {_REMEDY}"
    elif refresh and version:
        message = f"Installed kicad-tools {installed}. Release {version} ({source})."
    elif cached_on is None or (date.today() - cached_on).days >= _RECHECK_DAYS:
        try:
            age = _install_age(args, installed)
        except (OSError, RuntimeError, KeyError, TypeError, ValueError):
            age = None
        if age is not None and age >= _RECHECK_DAYS:
            message = (
                f"WARNING: kicad-tools {installed} was recorded {age} days ago. "
                "Run 'kct doctor --check-updates' to check the project pin."
            )
    if note or message:
        print((note + message).strip(), file=sys.stderr)
