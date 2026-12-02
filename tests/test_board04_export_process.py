"""Board04 export must retain its reviewed paid-drill contract in the package."""

import importlib.util
import io
import json
import runpy
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from kicad_tools.export.manufacturing import (
    ManufacturingPackage,
    ManufacturingResult,
    _create_project_zip,
)

BOARD = Path(__file__).resolve().parents[1] / "boards/04-stm32-devboard"


@pytest.mark.parametrize(("ref", "pin"), [("C16", "2"), ("U2", "25"), ("U2", "5")])
def test_published_front_mask_clears_the_rerouted_conductors(ref, pin):
    """Check the actual fabrication aperture against the copper in the shipped PCB."""
    from shapely.geometry import LineString, Point

    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.gerber_geometry import parse_gerber_geometry
    from kicad_tools.validate.mask_copper import default_request_for_manufacturer

    output = BOARD / "output"
    pcb = PCB.load(output / "stm32_devboard_routed.kicad_pcb")
    with zipfile.ZipFile(output / "manufacturing.zip") as bundle:
        with zipfile.ZipFile(io.BytesIO(bundle.read("kicad_project.zip"))) as project:
            assert project.read("stm32_devboard.kicad_pcb") == pcb.path.read_bytes()
        with zipfile.ZipFile(io.BytesIO(bundle.read("gerbers/gerbers.zip"))) as artwork:
            mask = artwork.read("stm32_devboard_routed-F_Mask.gts").decode()
    openings = parse_gerber_geometry(mask).geometry
    ox, oy = pcb.board_origin

    def absolute(pos):
        return pos[0] + ox, pos[1] + oy

    pad = next(p for p in pcb.get_footprint(ref).pads if p.number == pin)
    centre = Point(absolute(pcb.get_pad_position(ref, pin)))
    opening = next(p for p in openings.geoms if p.covers(centre))
    floor = default_request_for_manufacturer("jlcpcb-tier1").policy.clearance_mm
    for via in pcb.vias:
        gap = opening.distance(Point(absolute(via.position))) - via.size / 2
        assert gap >= floor, f"{ref}.{pin} to {via.net_name} via {via.uuid}: {gap:.6f} mm"
    for track in pcb.segments:
        if track.layer != "F.Cu":
            continue
        ends = [Point(absolute(p)) for p in (track.start, track.end)]
        if track.net_name == pad.net_name and any(opening.covers(p) for p in ends):
            continue  # The track terminates on its own land.
        gap = opening.distance(LineString(ends)) - track.width / 2
        assert gap >= floor, f"{ref}.{pin} to {track.net_name} track {track.uuid}: {gap:.6f} mm"


def load_recipe():
    spec = importlib.util.spec_from_file_location(
        "board04_export_recipe", BOARD / "generate_design.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def board(tmp_path):
    for name in (
        "stm32_devboard_routed.kicad_pcb",
        "stm32_devboard_routed.kicad_pro",
        "stm32_devboard_routed.kicad_dru",
        "manufacturing-requirements.json",
    ):
        shutil.copy2(BOARD / "output" / name, tmp_path / name)
    return tmp_path / "stm32_devboard_routed.kicad_pcb"


@pytest.mark.parametrize("stem_map", [False, True], ids=["bare-only", "both"])
def test_declared_currents_reach_routed_and_packaged_ampacity_checks(board, stem_map):
    from kicad_tools.cli.check_cmd import main as check
    from kicad_tools.sidecars import first_existing_net_class_map_sidecar

    output = board.parent
    schematic = output / "stm32_devboard.kicad_sch"
    shutil.copy2(BOARD / "output" / schematic.name, schematic)
    bare = output / "net_class_map.json"
    bare.write_text("{}")
    selected = board.with_suffix(".net_class_map.json") if stem_map else bare
    # A non-default rail width and an unrelated signal must survive the declaration.
    classes = {"+5V": {"name": "Power", "trace_width": 0.35}, "OSC_IN": {"name": "Clock"}}
    selected.write_text(json.dumps(classes))
    load_recipe().declare_ampacity_targets(board)

    package = ManufacturingPackage(board, schematic_path=schematic)
    result = ManufacturingResult(output_dir=output)
    package._generate_project_zip(output, result)
    assert result.project_zip_path, result.errors
    recipient = output / "recipient"
    with zipfile.ZipFile(result.project_zip_path) as archive:
        archive.extractall(recipient)

    options = ["--mfr", "jlcpcb-tier1", "--only", "ampacity", "--drc-only", "--format", "json"]
    for pcb in (board, recipient / "stm32_devboard.kicad_pcb"):
        report = pcb.with_suffix(".check.json")
        assert check([str(pcb), *options, "--output", str(report)]) == 0
        assert json.loads(report.read_text())["coverage"]["ampacity"]["status"] == "checked"
        sidecar = first_existing_net_class_map_sidecar([pcb.parent], pcb.stem)
        assert sidecar is not None
        data = json.loads(sidecar.read_text())
        assert data["+5V"] == {**classes["+5V"], "target_ampacity": 0.5}
        assert data["+3.3V"]["target_ampacity"] == 0.3
        assert data["OSC_IN"] == classes["OSC_IN"]


def move_user_led_corner(board, new_corner):
    """Move both ends of the joint, keeping the alternative route connected."""
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.sexp import parse_file, serialize_sexp

    doc = parse_file(board)
    pcb = PCB(doc)
    ox, oy = pcb.board_origin
    tracks = {s.uuid for s in pcb.segments if s.net_name == "/USER_LED" and s.layer == "F.Cu"}
    moved = 0
    for node in doc.find_children("segment"):
        if node.find_child("uuid").get_string(0) not in tracks:
            continue
        for field in ("start", "end"):
            at = node.find_child(field)
            point = round(at.get_float(0) - ox, 6), round(at.get_float(1) - oy, 6)
            if point == (36.25, 24.75):
                at.set_atom(0, round(ox + new_corner[0], 6))
                at.set_atom(1, round(oy + new_corner[1], 6))
                moved += 1
    assert moved == 2
    board.write_text(serialize_sexp(doc))
    before = board.read_bytes()
    runpy.run_path(str(BOARD / "manufacturing_process.py"))["repair_bypass_mask_escapes"](board)
    assert board.read_bytes() == before


@pytest.mark.parametrize("alternate", [False, True], ids=["reviewed", "safe-alternative"])
def test_export_preserves_reviewed_floors_in_project_zip(monkeypatch, board, alternate):
    if alternate:
        move_user_led_corner(board, (36.23, 24.75))
    recipe = load_recipe()
    schematic = board.parent / "stm32_devboard.kicad_sch"
    shutil.copy2(BOARD / "output/stm32_devboard.kicad_sch", schematic)
    recipe.write_portable_symbols(schematic)

    def export(package, output_dir):
        # Exercise the export's actual constraint writer if enabled, then its
        # actual ZIP, README and manifest writers. Rendering/assembly are
        # independent of this bug; the recipe verifies the manifest an export
        # reports (Issue #10755).
        result = ManufacturingResult(output_dir=output_dir)
        if package.config.emit_drc_constraints:
            package._write_drc_constraints(result)
        output_dir.mkdir()
        result.project_zip_path = _create_project_zip(package.pcb_path, output_dir)
        package._generate_readme(output_dir, result)
        package._generate_manifest(output_dir, result)
        return result

    monkeypatch.setattr(ManufacturingPackage, "export", export)
    assert recipe.generate_manufacturing(board, board.parent)
    with zipfile.ZipFile(board.parent / "manufacturing/kicad_project.zip") as archive:
        # The routed project is delivered under the root sheet's basename, the
        # one project KiCad opens with schematic and board together (#10108).
        project = json.loads(archive.read("stm32_devboard.kicad_pro"))
        assert project["meta"]["filename"] == "stm32_devboard.kicad_pro"
        assert archive.read("stm32_devboard.kicad_pcb") == board.read_bytes()
        assert "stm32_devboard_routed.kicad_pro" not in archive.namelist()
        for name in ("board04_symbols.kicad_sym", "kicad_tools_pwr.kicad_sym", "sym-lib-table"):
            assert archive.read(name) == (board.parent / name).read_bytes()
    rules = project["board"]["design_settings"]["rules"]
    assert rules["min_via_hole"] == 0.15
    assert rules["min_via_diameter"] == 0.30
    assert rules["min_via_annular_width"] == 0.075


def test_fresh_export_delivers_the_curated_readme_under_a_verifying_manifest(monkeypatch, tmp_path):
    """A fresh ordinary export ships the curated README the manifest hashed (Issue #10755).

    The recipe rewrote ``README.txt`` after ``export`` had hashed the generic
    one, so every fresh bundle failed ``verify_manifest`` on size and SHA-256
    while the recipe still reported success.  Native plotting and report
    rendering are replaced; the exporter's real pipeline writes the README
    and the manifest, as it does for the recipe's own export.
    """
    import hashlib

    from kicad_tools.export import assembly
    from kicad_tools.export.manufacturing import verify_manifest

    def fake_assembly_export(self, output_dir=None):
        od = Path(output_dir) if output_dir else self.config.output_dir
        od.mkdir(parents=True, exist_ok=True)
        bom = od / self.config.bom_filename.format(manufacturer=self.fab_family)
        cpl = od / self.config.pnp_filename.format(manufacturer=self.fab_family)
        bom.write_text("Comment,Designator\n")
        cpl.write_text("Ref,Val,X,Y\n")
        return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom, pnp_path=cpl)

    monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)
    monkeypatch.setattr(
        ManufacturingPackage, "_generate_report", lambda self, out_dir, result: None
    )

    output = tmp_path / "output"
    shutil.copytree(
        BOARD / "output",
        output,
        ignore=shutil.ignore_patterns("manufacturing", "manufacturing.zip"),
    )
    recipe = load_recipe()

    assert recipe.generate_manufacturing(output / "stm32_devboard_routed.kicad_pcb", output)

    mfr = output / "manufacturing"
    curated = recipe.CURATED_README.encode("utf-8")
    assert (mfr / "README.txt").read_bytes() == curated
    entry = json.loads((mfr / "manifest.json").read_bytes())["files"]["README.txt"]
    assert entry == {"sha256": hashlib.sha256(curated).hexdigest(), "size": len(curated)}
    assert verify_manifest(mfr / "manifest.json") == []


def test_export_refuses_a_readme_rewritten_after_the_manifest(monkeypatch, board):
    """The reported failure: success with a README the manifest no longer describes."""

    def stale_export(package, output_dir):
        result = ManufacturingResult(output_dir=output_dir)
        output_dir.mkdir()
        package._generate_readme(output_dir, result)
        package._generate_manifest(output_dir, result)
        result.readme_path.write_text("rewritten after the manifest hashed it")
        return result

    monkeypatch.setattr(ManufacturingPackage, "export", stale_export)
    assert not load_recipe().generate_manufacturing(board, board.parent)


def test_export_refuses_an_export_that_reports_no_manifest(monkeypatch, board):
    def manifestless_export(package, output_dir):
        return ManufacturingResult(output_dir=output_dir)

    monkeypatch.setattr(ManufacturingPackage, "export", manifestless_export)
    assert not load_recipe().generate_manufacturing(board, board.parent)


def test_export_rejects_unselected_paid_option(monkeypatch, board):
    (board.parent / "manufacturing-requirements.json").write_text("{}")

    def unexpected_export(*args, **kwargs):
        pytest.fail("Export must not run without the reviewed option")

    monkeypatch.setattr(ManufacturingPackage, "export", unexpected_export)
    with pytest.raises(ValueError, match="Select the reviewed paid"):
        load_recipe().generate_manufacturing(board, board.parent)


def test_export_blocks_alternate_trace_under_the_u2_mask(monkeypatch, board):
    move_user_led_corner(board, (35.1625, 25.451))
    archive = board.parent / "manufacturing.zip"
    archive.write_bytes(b"previous manufacturing package")
    before = board.read_bytes()

    def unexpected_export(*args, **kwargs):
        pytest.fail("The shifted USER_LED trace reached package export")

    monkeypatch.setattr(ManufacturingPackage, "export", unexpected_export)
    with pytest.raises(ValueError, match=r"U2/25.*USER_LED.*0\.090 mm"):
        load_recipe().generate_manufacturing(board, board.parent)
    assert board.read_bytes() == before
    assert archive.read_bytes() == b"previous manufacturing package"
    assert not (board.parent / "manufacturing").exists()


def test_export_rejects_the_seed_42_boot0_pass_through(board):
    from kicad_tools.schema.pcb import PCB

    pcb = PCB.load(board)
    pcb.add_trace((30.3, 18.65), (33.65, 22), width=0.2, layer="F.Cu", net="/BOOT0")
    pcb.save(board)
    with pytest.raises(ValueError, match=r"U2/44.*BOOT0"):
        load_recipe().generate_manufacturing(board, board.parent)
    assert not (board.parent / "manufacturing").exists()


def test_export_requires_the_reviewed_oscillator_pad_to_have_an_opening(board):
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.sexp import parse_file, parse_string, serialize_sexp

    doc = parse_file(board)
    pad = next(p for p in PCB(doc).get_footprint("U2").pads if p.number == "5")
    node = next(n for n in doc.find_all("pad") if n.find_child("uuid").get_string(0) == pad.uuid)
    node.append(parse_string("(solder_mask_margin -0.2)"))  # Closes the 0.30 mm pad opening.
    board.write_text(serialize_sexp(doc))
    with pytest.raises(ValueError, match="missing front mask opening: U2/5"):
        load_recipe().generate_manufacturing(board, board.parent)
    assert not (board.parent / "manufacturing").exists()


def test_export_requires_complete_mask_measurements(monkeypatch, board):
    from kicad_tools.validate import mask_copper_geometry

    monkeypatch.setattr(
        mask_copper_geometry,
        "_resolve_native_python_command",
        lambda *_: (None, "no native object reader"),
    )
    with pytest.raises(ValueError, match="front mask check incomplete: .*no native object reader"):
        load_recipe().generate_manufacturing(board, board.parent)
    assert not (board.parent / "manufacturing").exists()


def test_paid_gate_reports_failure_from_json_when_stderr_empty(monkeypatch, tmp_path):
    script = BOARD.parents[1] / "scripts/ci/check_routed_drc_internal.py"
    spec = importlib.util.spec_from_file_location("board04_paid_gate", script)
    assert spec and spec.loader
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)

    def check(command, **kwargs):
        Path(command[-1]).write_text(
            json.dumps({"meta_checks": {"manifest": {"status": "FAILED", "detail": "STALE"}}})
        )
        return subprocess.CompletedProcess(command, 2, stdout="", stderr="")

    monkeypatch.setattr(gate.subprocess, "run", check)
    with pytest.raises(RuntimeError, match="STALE"):
        gate._run_paid_drill_check(tmp_path / "board.kicad_pcb", None)


def test_portable_capacitor_preserves_cached_symbol_and_instance_fields(tmp_path):
    from kicad_tools.sexp import parse_file, serialize_sexp

    recipe = load_recipe()
    schematic = tmp_path / "stm32_devboard.kicad_sch"
    shutil.copy2(BOARD / "output/stm32_devboard.kicad_sch", schematic)
    before = parse_file(schematic)
    # Exercise a stock binding even once the committed artifact is portable.
    for symbol in before.find_child("lib_symbols").find_children("symbol"):
        if symbol.get_string(0).endswith(":C_Small"):
            symbol.set_atom(0, "Device:C_Small")
    for symbol in before.find_children("symbol"):
        if symbol.find_child("lib_id").get_string(0).endswith(":C_Small"):
            symbol.find_child("lib_id").set_atom(0, "Device:C_Small")
    schematic.write_text(serialize_sexp(before))
    recipe.write_portable_symbols(schematic)
    after = parse_file(schematic)
    for symbol in after.find_child("lib_symbols").find_children("symbol"):
        if symbol.get_string(0) == "board04_symbols:C_Small":
            cached = serialize_sexp(symbol)
            symbol.set_atom(0, "Device:C_Small")
    for symbol in after.find_children("symbol"):
        if symbol.find_child("lib_id").get_string(0) == "board04_symbols:C_Small":
            symbol.find_child("lib_id").set_atom(0, "Device:C_Small")
    assert serialize_sexp(after) == serialize_sexp(before)
    local = parse_file(tmp_path / "board04_symbols.kicad_sym").find_child("symbol")
    local.set_atom(0, "board04_symbols:C_Small")
    assert serialize_sexp(local) == cached
    assert "${KIPRJMOD}/board04_symbols.kicad_sym" in (tmp_path / "sym-lib-table").read_text()
    content = schematic.read_bytes()
    recipe.write_portable_symbols(schematic)
    assert schematic.read_bytes() == content
