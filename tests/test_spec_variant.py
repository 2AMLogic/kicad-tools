"""The assembly designation follows the chosen board into a standalone bundle."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from kicad_tools.cli import main
from kicad_tools.export.manufacturing import verify_manifest


def write_spec(path, variant=None):
    project = {"name": "Controller", "revision": "D"}
    if variant is not None:
        project["variant"] = variant
    data = {"project": project, "progress": {"phase": "review", "blockers": ["Held"]}}
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture
def pcb(tmp_path):
    source = Path(__file__).resolve().parents[1] / "boards/00-simple-led/output"
    project = tmp_path / "design"
    project.mkdir()
    for ext in ("kicad_pcb", "kicad_sch", "kicad_pro"):
        shutil.copyfile(source / f"simple_led.{ext}", project / f"board.{ext}")
    return project / "board.kicad_pcb"


def export(pcb, output, *options):
    return main(
        [
            "export",
            str(pcb),
            "-o",
            str(output),
            "--mfr",
            "jlcpcb",
            "--skip-preflight",
            "--no-auto-lcsc",
            "--no-silk-fix",
            "--no-gerbers",
            "--no-project-zip",
            "--no-report",
            *options,
        ]
    )


def receipt(path):
    manifest = path / "manifest.json"
    assert verify_manifest(manifest) == []
    return json.loads(manifest.read_text())


@pytest.mark.parametrize(
    "variant",
    [
        {"role": "working", "label": "Relay-free [A]"},
        {"role": "comparison", "label": "Relay [blue]"},
        {"role": "archived"},
        None,
    ],
)
def test_status_keeps_revision_and_phase(tmp_path, capsys, variant):
    spec = str(write_spec(tmp_path / "project.kct", variant))
    assert main(["spec", "validate", spec, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["warnings"] == []
    assert main(["spec", "status", spec, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    project = {"name": "Controller", "revision": "D"}
    if variant:
        project["variant"] = variant
    assert payload["project"] == project
    assert payload["phase"] == "review"
    assert payload["blockers"] == ["Held"]
    assert main(["spec", "status", spec]) == 0
    output = capsys.readouterr().out
    assert "Controller vD" in output
    if variant:
        assert f"Assembly variant: {variant['role']}" in output
        if "label" in variant:
            assert variant["label"] in output
    else:
        assert "Assembly variant" not in output


@pytest.mark.parametrize("variant", [{"role": "released"}, {"label": "No role"}])
def test_validate_rejects_invalid_or_missing_role(tmp_path, capsys, variant):
    spec = str(write_spec(tmp_path / "project.kct", variant))
    assert main(["spec", "validate", spec, "--format", "json"]) == 1
    assert "project.variant.role" in " ".join(json.loads(capsys.readouterr().out)["errors"])


def test_relocated_packages_identify_same_stem_and_revision(pcb, tmp_path):
    for variant in [
        {"role": "working", "label": "Relay-free"},
        {"role": "comparison", "label": "Relay"},
        {"role": "archived"},
    ]:
        project = tmp_path / variant["role"]
        shutil.copytree(pcb.parent, project)
        write_spec(project / "project.kct", {**variant, "internal_note": "spec only"})
        output = tmp_path / f"bundle-{variant['role']}"
        assert export(project / pcb.name, output) == 0
        archived_bundle = output.rename(tmp_path / f"copied-{variant['role']}")
        shutil.rmtree(project)
        manifest = receipt(archived_bundle)
        assert manifest["board"]["pcb_file"] == "board.kicad_pcb"
        assert manifest["assembly_variant"] == {"name": "Controller", "revision": "D", **variant}


def test_export_uses_selected_spec_and_refreshes_the_receipt(pcb, tmp_path):
    output = tmp_path / "out"
    assert export(pcb, output) == 0
    assert "assembly_variant" not in receipt(output)
    write_spec(pcb.parent / "project.kct", {"role": "working"})
    override = write_spec(tmp_path / "alternate.kct", {"role": "comparison"})
    assert export(pcb, output, "--spec", str(override)) == 0
    assert receipt(output)["assembly_variant"]["role"] == "comparison"
    assert export(pcb, output, "--spec", str(override), "--no-spec") == 0
    assert "assembly_variant" not in receipt(output)
    write_spec(pcb.parent / "project.kct")
    assert export(pcb, output) == 0
    assert "assembly_variant" not in receipt(output)


def test_export_preserves_variant_with_an_unrelated_spec_error(pcb, tmp_path):
    spec = write_spec(pcb.parent / "project.kct", {"role": "working"})
    data = yaml.safe_load(spec.read_text())
    data["decisions"] = "invalid decisions list"
    spec.write_text(yaml.safe_dump(data))
    output = tmp_path / "bundle"
    assert export(pcb, output) == 0
    assert receipt(output)["assembly_variant"] == {
        "name": "Controller",
        "revision": "D",
        "role": "working",
    }
    previous_manifest = (output / "manifest.json").read_bytes()
    data["project"]["variant"]["role"] = "released"
    spec.write_text(yaml.safe_dump(data))
    assert export(pcb, output) != 0
    assert (output / "manifest.json").read_bytes() == previous_manifest
