#!/usr/bin/env python3
"""Render a board from its source and from its self-contained package (issue #7688).

``kct export`` and ``kct readiness`` copy the 3D bodies a board's ``(model ...)``
refs resolve to into ``3dmodels/`` inside ``kicad_project.zip``, and rewrite the
packaged refs to ``${KIPRJMOD}/3dmodels/...``. This script produces the
acceptance evidence for that: one kicad-cli renders four PNGs of one board --

``source``   the checked board beside the project's own 3D bodies,
             ``KICADn_3DMODEL_DIR`` pointed at a model library
``repeat``   the same again, to measure the renderer's own noise
``package``  the board from a freshly built ``kicad_project.zip``, unzipped into
             an empty directory, with **no** model-library variable set at all
``bare``     the checked board alone in its own directory, with no model library
             and none of the project's bodies (the negative control)

-- and reports their SHA-256 digests and the share of pixels that differ
between them. kicad-cli's render is not bit-deterministic: two renders of one
board differ in roughly 0.7 % of pixels on 10.0.6 and 10.0.8. So the verdict is
a documented tolerance, not pixel equality: the package render passes when it
differs from the source render by no more than twice the ``source``/``repeat``
noise (plus 0.1 % of the image), while the ``bare`` render differs by more than
that -- which shows the bodies are what the package is supplying. The exit
status is 0 exactly when it passes, and a package that leaves any model ref
dangling never passes: a body lost from the package and from the render alike
would otherwise look identical. kicad-cli runs as a black box: nothing here
reads KiCad source.

By default kicad-cli is the pinned CI image (read from ``ci.yml``, Issue #6962)
through Docker, with the pinned library tables in a scratch ``KICAD_CONFIG_HOME``.
``--allow-unpinned-kicad`` uses the host binary instead and records its version:
a quick local look, not committable evidence. The model library defaults to the
synced pinned subset (``kct models sync``). Pillow is required for the
comparison (``uv run --extra screenshot ...``).

The script drives the pinned image itself rather than through
``kicad_toolchain.evidence_toolchain`` (#7901): that session's Docker shim
mounts the synced model subset as ``${KICAD10_3DMODEL_DIR}``, which is exactly
what the ``package`` render must not see.

Example::

    uv run --extra screenshot python scripts/research/render_bundled_models_pair.py \\
        boards/01-voltage-divider/output/voltage_divider_routed.kicad_pcb \\
        --out-dir /tmp/kicad-7688-render-pair
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

#: Every variable through which a model ref could reach a host library.
MODEL_VARIABLES = (
    "KICAD10_3DMODEL_DIR",
    "KICAD9_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR",
    "KICAD7_3DMODEL_DIR",
    "KICAD6_3DMODEL_DIR",
    "KCT_LCSC_3D_DIR",
)
_RENDER_ARGS = (
    "--quality",
    "basic",
    "--side",
    "top",
    "--rotate",
    "-70,0,0",
    "--perspective",
    "--background",
    "opaque",
    "--width",
    "1200",
    "--height",
    "675",
)
#: A pixel counts as different once any colour channel moved by more than this
#: (0-255). The renderer's run-to-run noise stays below it.
_CHANNEL_DELTA = 16
#: Tolerance for ``package`` against ``source``: this multiple of the measured
#: ``source``/``repeat`` noise, plus this share of the image.
_TOLERANCE_MULTIPLE = 2.0
_TOLERANCE_FLOOR = 0.001

#: ``(argv prefix, subprocess environment)``: ``[*prefix, "pcb", "render", ...]``
#: runs kicad-cli with exactly that environment.
Command = tuple[list[str], dict[str, str]]


def build_package(board: Path, model_dir: Path, destination: Path) -> tuple[Path, dict[str, Any]]:
    """Write ``kicad_project.zip`` for *board* with *model_dir* as its model library.

    Returns the archive and the manifest's ``models`` section describing the
    bundle. The board resolves exactly as it would on a host whose model
    library is *model_dir* and that has no LCSC cache; the process environment
    is left alone.
    """
    from kicad_tools.export.manufacturing import _create_project_zip
    from kicad_tools.export.project_models import bundle_project_models

    variables = dict.fromkeys(MODEL_VARIABLES[:5], str(model_dir))
    variables[MODEL_VARIABLES[5]] = str(destination / "no-lcsc-cache")
    # ``${KIPRJMOD}`` is the board's own directory: the project's bodies resolve
    # in the export exactly as they do beside the source board.
    variables["KIPRJMOD"] = str(board.resolve().parent)
    bundle = bundle_project_models(board.read_bytes(), pcb_path=board, variables=variables)
    destination.mkdir(parents=True, exist_ok=True)
    return _create_project_zip(board, destination, models=bundle), bundle.to_dict()


def stage_source(board: Path, directory: Path) -> Path:
    """Copy *board* into *directory* with the project's own 3D bodies beside it.

    kicad-cli writes beside the board it renders, so the render is of a copy;
    but a ``${KIPRJMOD}`` or relative model ref resolves against that copy's
    directory, so the project's bodies are copied at their relative paths.
    Without them the source render would lose those bodies, and the package
    (which carries them) would be compared against a render that never showed
    them. Returns the staged board.
    """
    from kicad_tools.pcb.lcsc_guard import MODEL_SUFFIXES

    staged = directory / board.name
    shutil.copyfile(board, staged)
    for path in sorted(board.parent.rglob("*")):
        if path.suffix.lower() in MODEL_SUFFIXES and path.is_file():
            target = directory / path.relative_to(board.parent)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    return staged


def unzip_into(archive: Path, directory: Path) -> Path:
    """Extract *archive* into the empty *directory*; return the packaged board."""
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = directory / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))
    (board,) = directory.rglob("*.kicad_pcb")
    return board


def model_free_env(base: Mapping[str, str]) -> dict[str, str]:
    """*base* without any 3D-model library variable, so no body can come from the host."""
    env = dict(base)
    for name in MODEL_VARIABLES:
        env.pop(name, None)
    return env


def docker_command(
    image: str, mounts: Sequence[tuple[Path, str]], env: Mapping[str, str], workdir: Path
) -> Command:
    """Run kicad-cli from the pinned *image* with *env* as its environment.

    Each mount is bound (read-write or read-only) at its own host path, so a
    path in an argument means the same thing on both sides. No network. The
    environment reaches the container through ``-e`` flags only.
    """
    cmd = ["docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none"]
    if hasattr(os, "getuid"):
        cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
    for path, mode in mounts:
        cmd += ["-v", f"{path}:{path}:{mode}"]
    for name, value in env.items():
        cmd += ["-e", f"{name}={value}"]
    return [*cmd, "-w", str(workdir), "--entrypoint", "kicad-cli", image], dict(os.environ)


def host_command(env: Mapping[str, str]) -> Command:
    """Run the host ``kicad-cli`` with *env* as its environment."""
    return ["kicad-cli"], dict(env)


def run(command: Command, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run a kicad-cli subcommand; raise with its stderr when it fails."""
    prefix, env = command
    completed = subprocess.run(
        [*prefix, *arguments],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
        env=env,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"kicad-cli failed ({completed.returncode}): {completed.stderr.strip()}")
    return completed


def render(command: Command, board: Path, output: Path) -> str:
    """Render *board* to *output*; return what kicad-cli printed."""
    output.unlink(missing_ok=True)
    completed = run(command, ["pcb", "render", "--output", str(output), *_RENDER_ARGS, str(board)])
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError(
            f"kicad-cli pcb render produced no image for {board}: {completed.stderr}"
        )
    return completed.stderr.strip()


def pixel_difference(first: Path, second: Path) -> dict[str, Any]:
    """How much two PNGs differ, as shares of the image.

    ``changed`` counts every pixel whose colour moved at all; ``different``
    counts those where some colour channel moved by more than :data:`_CHANNEL_DELTA`,
    which is where the renderer's own run-to-run noise ends.
    """
    from PIL import Image, ImageChops

    with Image.open(first) as a, Image.open(second) as b:
        if a.size != b.size:
            return {"size": [list(a.size), list(b.size)], "changed": 1.0, "different": 1.0}
        red, green, blue = ImageChops.difference(a.convert("RGB"), b.convert("RGB")).split()
        peak = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    histogram = peak.histogram()
    total = a.width * a.height
    return {
        "size": list(a.size),
        "changed": round((total - histogram[0]) / total, 5),
        "different": round(sum(histogram[_CHANNEL_DELTA + 1 :]) / total, 5),
    }


def judge(comparison: dict[str, dict[str, Any]], bundled: int, dangling: int = 0) -> dict[str, Any]:
    """The tolerance and the verdict for the ``noise``, ``drift`` and ``missing`` comparisons.

    ``drift`` (package against source) must stay within twice ``noise`` (two
    renders of the source) plus a floor. When bodies were bundled, ``missing``
    (the bare board against the source) must exceed that same limit: otherwise
    the source render shows no bodies to begin with, and a match proves nothing.
    A package with *dangling* refs (a body neither the package nor its source
    resolved) never passes: the two renders can agree on the missing body.
    """
    limit = round(_TOLERANCE_MULTIPLE * comparison["noise"]["different"] + _TOLERANCE_FLOOR, 5)
    passes = (
        comparison["drift"]["different"] <= limit
        and (comparison["missing"]["different"] > limit or not bundled)
        and not dangling
    )
    return {
        "limit": limit,
        "passes": passes,
        "verdict": (
            "the package render shows the bodies the source render shows"
            if passes
            else "the package render does NOT show the bodies the source render shows"
            + (f" ({dangling} model ref(s) resolve to no file)" if dangling else "")
        ),
    }


def png_record(path: Path) -> dict[str, Any]:
    """Name, size and SHA-256 of a PNG, and its pixel size."""
    from PIL import Image

    data = path.read_bytes()
    with Image.open(path) as image:
        pixels = list(image.size)
    return {
        "file": path.name,
        "size": len(data),
        "pixels": pixels,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("pcb", type=Path, help="the checked board (.kicad_pcb)")
    parser.add_argument("--model-dir", type=Path, help="model library for the source render")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument(
        "--allow-unpinned-kicad",
        action="store_true",
        help="use the host kicad-cli (recorded; not committable evidence)",
    )
    args = parser.parse_args(argv)
    try:
        import PIL  # noqa: F401
    except ImportError:
        print("Error: pillow is required (uv run --extra screenshot ...).", file=sys.stderr)
        return 2

    from kicad_tools.cli.kicad_toolchain import (
        KICAD_CONFIG_HOME_ENV,
        PINNED_KICAD_VERSION,
        docker_image,
        populate_config_home,
        version_number,
    )
    from kicad_tools.pcb.models3d_pinned import pinned_model_dir

    board = args.pcb.resolve()
    if not board.is_file():
        print(f"Error: no board at {board}", file=sys.stderr)
        return 2
    model_dir = args.model_dir or pinned_model_dir()
    if model_dir is None or not model_dir.is_dir():
        print(
            "Error: no model library. Run `kct models sync` or pass --model-dir.", file=sys.stderr
        )
        return 2
    model_dir = model_dir.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    image = docker_image()

    with tempfile.TemporaryDirectory(prefix="kct-7688-render-") as scratch:
        work = Path(scratch).resolve()
        source = work / "source"
        source.mkdir()
        source_board = stage_source(board, source)  # a copy: kicad-cli writes beside it
        bare_dir = work / "bare"
        bare_dir.mkdir()
        bare_board = bare_dir / board.name  # the negative control keeps none of the bodies
        shutil.copyfile(board, bare_board)
        package = work / "package"
        package.mkdir()
        home = work / "home"
        home.mkdir()
        config = populate_config_home(work / "config")
        # kicad-cli sees the pinned tables and nothing of the host: no model
        # variable, no LCSC cache, a scratch HOME for what it writes.
        base = model_free_env(
            {
                KICAD_CONFIG_HOME_ENV: str(config),
                "HOME": str(home),
                "PATH": os.environ.get("PATH", ""),
            }
        )
        mounts = [(work, "rw"), (model_dir, "ro")]

        def pinned(env: Mapping[str, str]) -> Command:
            """kicad-cli of the pinned image, with *env* as the container's environment."""
            return docker_command(image, mounts, env, work)

        if args.allow_unpinned_kicad:
            command = host_command
            toolchain: dict[str, Any] = {
                "host": "kicad-cli",
                "evidence": "host kicad-cli: not committable evidence (Issue #6962)",
            }
        else:
            command = pinned
            toolchain = {"image": image, "evidence": "pinned CI image through Docker"}
        toolchain.update(
            version=version_number(run(command(base), ["version"]).stdout),
            pinned_version=PINNED_KICAD_VERSION,
        )
        here = Path.cwd().resolve()
        record: dict[str, Any] = {
            "board": str(board.relative_to(here) if board.is_relative_to(here) else board),
            "board_sha256": hashlib.sha256(board.read_bytes()).hexdigest(),
            "kicad_cli": toolchain,
            "model_dir": {
                "name": model_dir.name,
                "files": sum(1 for _ in model_dir.rglob("*.step")),
            },
            "render": list(_RENDER_ARGS),
        }

        archive, models = build_package(board, model_dir, work / "bundle")
        record["models"] = models
        packaged = unzip_into(archive, package)
        with_library = dict(base)
        with_library.update(dict.fromkeys(MODEL_VARIABLES[:5], str(model_dir)))

        logs = {}
        for name, target, env in (
            ("source", source_board, with_library),
            ("repeat", source_board, with_library),
            ("package", packaged, base),
            ("bare", bare_board, base),
        ):
            logs[name] = render(command(env), target, work / f"{name}.png")
            shutil.copyfile(work / f"{name}.png", out_dir / f"{name}.png")
        record["png"] = {name: png_record(out_dir / f"{name}.png") for name in logs}

        def between(first: str, second: str) -> dict[str, Any]:
            return pixel_difference(out_dir / f"{first}.png", out_dir / f"{second}.png")

        comparison = {
            "noise": between("source", "repeat"),
            "drift": between("package", "source"),
            "missing": between("bare", "source"),
        }
        decision = judge(comparison, models["counts"]["bundled"], models["counts"]["dangling"])
        record["comparison"] = {
            **comparison,
            **decision,
            "channel_delta": _CHANNEL_DELTA,
            "note": (
                "shares of pixels beyond channel_delta; drift is the package against the "
                "source, noise two renders of the source, missing the bare board against it"
            ),
        }
        record["kicad_cli_stderr"] = logs

    record["verdict"] = decision["verdict"]
    (out_dir / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    print(
        json.dumps({key: record[key] for key in ("kicad_cli", "comparison", "verdict")}, indent=2)
    )
    return 0 if decision["passes"] else 1


if __name__ == "__main__":
    sys.exit(main())
