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
import tempfile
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


def _diff_side(spec: str) -> Path:
    """The working-tree location of a ``check --diff`` side (path or ``REV:path``)."""
    if Path(spec).exists():
        return Path(spec)
    _rev, sep, rel = spec.partition(":")
    if not sep:
        return Path(spec)
    if rel.startswith(("./", "../")):
        return Path(rel)
    # git reads any other REV:path relative to the repository root.
    cwd = Path.cwd()
    root = next((d for d in (cwd, *cwd.parents) if (d / ".git").exists()), cwd)
    return root / rel


def _find_record(target: Path, *, walk: bool) -> Path | None:
    """The install record governing ``target``, within its repository."""
    root = target.resolve()
    if not root.is_dir():
        root = root.parent
    for directory in (root, *root.parents):
        path = directory / ".kct" / "install-metadata.json"
        if path.is_file():
            return path
        if not walk or (directory / ".git").exists():
            break
    return None


def _install_age(args: argparse.Namespace, installed: str) -> int | None:
    diff = getattr(args, "diff", None) if args.command == "check" else None
    if diff:
        targets = [_diff_side(spec) for spec in diff]
    else:
        targets = [Path(getattr(args, _PROJECT_ARGS[args.command], None) or ".")]
    records = {_find_record(t, walk=args.command != "doctor") for t in targets}
    # Sides governed by different records leave the project ambiguous.
    path = records.pop() if len(records) == 1 else None
    if path is None:
        return None
    data = _read(path)
    recorded = data.get("kct_version")
    if not isinstance(recorded, str):
        return None
    from kicad_tools.doctor import normalize_version

    if normalize_version(recorded) != normalize_version(installed):
        return None
    return (date.today() - date.fromisoformat(data["install_date"])).days


def _write_cache(path: Path, content: str) -> None:
    """Publish atomically through a staging file private to this writer.

    The cache is user-wide, so concurrent refreshes must not share a
    temporary name. Losing the cache to a crash is harmless: no fsync.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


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
            today = date.today()
            try:
                _write_cache(
                    _cache_path(),
                    json.dumps({"version": version, "checked": today.isoformat()}),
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
