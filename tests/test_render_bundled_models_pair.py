"""The render-pair harness behind the 3D model bundle evidence (issue #7688).

``scripts/research/render_bundled_models_pair.py`` builds a board's
``kicad_project.zip``, unzips it into an empty directory and renders it beside
the checked board. Its kicad-cli runs need Docker and the pinned image, so what
is pinned here is everything around them: the package it builds, the
environment each render is given, the Docker command shape, and the tolerance
that turns three pixel comparisons into a verdict.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "research" / "render_bundled_models_pair.py"


def _load():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("render_bundled_models_pair_7688", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = _load()
RESISTOR = "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"


def _comparison(noise: float, drift: float, missing: float) -> dict:
    return {
        name: {"changed": value, "different": value}
        for name, value in (("noise", noise), ("drift", drift), ("missing", missing))
    }


def test_build_package_bundles_from_the_given_library_without_touching_the_environment(
    tmp_path, monkeypatch
):
    library = tmp_path / "lib"
    body = library / "Resistor_SMD.3dshapes" / "R_0805_2012Metric.step"
    body.parent.mkdir(parents=True)
    body.write_bytes(b"ISO-10303-21 resistor body")
    board = tmp_path / "board" / "board.kicad_pcb"
    board.parent.mkdir()
    board.write_text(
        '(kicad_pcb\n\t(footprint "Lib:R"\n'
        '\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n'
        f'\t\t(model "{RESISTOR}" (offset (xyz 0 0 0)))\n'
        "\t)\n)\n"
    )
    board.with_suffix(".kicad_pro").write_text("{}\n")
    monkeypatch.delenv("KICAD10_3DMODEL_DIR", raising=False)

    archive, models = harness.build_package(board, library, tmp_path / "bundle")

    assert models["counts"] == {"bundled": 1, "dangling": 0, "excluded": 0, "embedded": 0}
    with zipfile.ZipFile(archive) as zf:
        assert sorted(zf.namelist()) == [
            "3dmodels/ATTRIBUTION.md",
            "3dmodels/Resistor_SMD.3dshapes/R_0805_2012Metric.step",
            "board.kicad_pcb",
            "board.kicad_pro",
        ]
        assert b'"${KIPRJMOD}/3dmodels/Resistor_SMD.3dshapes/R_0805_2012Metric.step"' in zf.read(
            "board.kicad_pcb"
        )
    assert "KICAD10_3DMODEL_DIR" not in os.environ


def test_unzip_into_an_empty_directory_returns_the_packaged_board(tmp_path):
    archive = tmp_path / "kicad_project.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("proj/board.kicad_pcb", b"(kicad_pcb)")
        zf.writestr("proj/3dmodels/x.step", b"body")
    target = tmp_path / "recipient"
    target.mkdir()

    board = harness.unzip_into(archive, target)

    assert board == target / "proj" / "board.kicad_pcb"
    assert (target / "proj" / "3dmodels" / "x.step").read_bytes() == b"body"

    # An archive that holds more than one board has no single packaged board.
    with zipfile.ZipFile(archive, "a") as zf:
        zf.writestr("proj/other.kicad_pcb", b"(kicad_pcb)")
    with pytest.raises(ValueError):
        harness.unzip_into(archive, tmp_path / "second-recipient")


def test_model_free_env_drops_every_model_variable():
    base = dict.fromkeys(harness.MODEL_VARIABLES, "/somewhere")
    base["PATH"] = "/usr/bin"

    env = harness.model_free_env(base)

    assert env == {"PATH": "/usr/bin"}
    assert set(harness.MODEL_VARIABLES) >= {
        "KICAD10_3DMODEL_DIR",
        "KICAD6_3DMODEL_DIR",
        "KCT_LCSC_3D_DIR",
    }


def test_docker_command_binds_the_environment_and_mounts_only(tmp_path):
    env = {"KICAD_CONFIG_HOME": "/cfg", "HOME": "/home"}

    prefix, subprocess_env = harness.docker_command(
        "kicad/kicad@sha256:abc", [(tmp_path, "rw"), (tmp_path / "models", "ro")], env, tmp_path
    )

    assert prefix[:5] == ["docker", "run", "--rm", "--platform", "linux/amd64"]
    assert "--network" in prefix and "none" in prefix
    assert prefix.count("-v") == 2
    assert (
        f"{tmp_path}:{tmp_path}:rw" in prefix
        and f"{tmp_path}/models:{tmp_path}/models:ro" in prefix
    )
    assert prefix[-5:] == [
        "-w",
        str(tmp_path),
        "--entrypoint",
        "kicad-cli",
        "kicad/kicad@sha256:abc",
    ]
    # The container's environment travels in -e flags; the docker client's own is the host's.
    assert "KICAD_CONFIG_HOME=/cfg" in prefix and "HOME=/home" in prefix
    assert subprocess_env


@pytest.mark.parametrize(
    "noise, drift, missing, bundled, passes",
    [
        (0.00073, 0.00070, 0.0306, 2, True),  # the recorded board 01 pair
        (0.00000, 0.00000, 0.0000, 0, True),  # nothing bundled, nothing to show
        (0.00073, 0.01500, 0.0306, 2, False),  # half the bodies missing
        (0.00073, 0.00070, 0.0000, 2, False),  # control shows no bodies: proves nothing
    ],
    ids=["recorded-pair", "no-bodies", "half-missing", "empty-control"],
)
def test_judge_holds_drift_to_the_renderers_own_noise(noise, drift, missing, bundled, passes):
    decision = harness.judge(_comparison(noise, drift, missing), bundled)

    assert decision["passes"] is passes
    assert decision["verdict"].startswith("the package render shows") is passes
    assert decision["limit"] == pytest.approx(2 * noise + 0.001)


def _png(path: Path, image) -> Path:
    image.save(path)
    return path


def test_pixel_difference_separates_noise_from_a_missing_body(tmp_path):
    try:
        from PIL import Image, ImageChops
    except ImportError:
        pytest.skip("pillow is not installed")
    board = Image.new("RGB", (20, 10), (40, 120, 60))
    with_body = board.copy()
    with_body.paste((200, 200, 200), (5, 2, 15, 8))  # a 10 x 6 body: 30 % of the pixels
    flicker = ImageChops.add(with_body, Image.new("RGB", with_body.size, (1, 0, 0)))
    source = _png(tmp_path / "source.png", with_body)
    noisy = _png(tmp_path / "flicker.png", flicker)
    bare = _png(tmp_path / "bare.png", board)
    small = _png(tmp_path / "small.png", Image.new("RGB", (10, 10)))

    # A one-level flicker on every pixel is the renderer's noise; the absent body is not.
    assert harness.pixel_difference(source, noisy) == {
        "size": [20, 10],
        "changed": 1.0,
        "different": 0.0,
    }
    assert harness.pixel_difference(source, bare) == {
        "size": [20, 10],
        "changed": 0.3,
        "different": 0.3,
    }
    # The peak channel matters, not the luminance: a red-only shift of 40 levels is a body.
    red = ImageChops.add(with_body, Image.new("RGB", with_body.size, (40, 0, 0)))
    red_only = _png(tmp_path / "red.png", red)
    assert harness.pixel_difference(source, red_only)["different"] == 1.0
    assert harness.pixel_difference(source, small)["different"] == 1.0


def test_a_project_body_resolves_in_the_export_and_beside_the_source_render(tmp_path):
    library = tmp_path / "lib"
    library.mkdir()
    board = tmp_path / "project" / "board.kicad_pcb"
    (board.parent / "shapes").mkdir(parents=True)
    (board.parent / "shapes" / "gen.step").write_bytes(b"ISO-10303-21 project body")
    (board.parent / "notes.txt").write_text("not a body")
    board.write_text(
        '(kicad_pcb\n\t(footprint "Lib:R"\n'
        '\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n'
        '\t\t(model "${KIPRJMOD}/shapes/gen.step" (offset (xyz 0 0 0)))\n'
        "\t)\n)\n"
    )
    board.with_suffix(".kicad_pro").write_text("{}\n")

    archive, models = harness.build_package(board, library, tmp_path / "bundle")

    assert models["counts"] == {"bundled": 1, "dangling": 0, "excluded": 0, "embedded": 0}
    with zipfile.ZipFile(archive) as zf:
        assert zf.read("3dmodels/shapes/gen.step") == b"ISO-10303-21 project body"
    staged_dir = tmp_path / "source"
    staged_dir.mkdir()
    staged = harness.stage_source(board, staged_dir)
    assert staged == staged_dir / "board.kicad_pcb"
    assert (staged_dir / "shapes" / "gen.step").read_bytes() == b"ISO-10303-21 project body"
    assert not (staged_dir / "notes.txt").exists()  # only 3D bodies travel with the source


def test_judge_never_passes_a_package_with_a_dangling_ref():
    # Both renders lack the body, so the pixels agree; the manifest says it is missing.
    decision = harness.judge(_comparison(0.00073, 0.00070, 0.0306), 2, dangling=1)

    assert decision["passes"] is False
    assert "1 model ref(s) resolve to no file" in decision["verdict"]
