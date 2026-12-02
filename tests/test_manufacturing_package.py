"""Tests for the manufacturing package generator."""

import csv
import errno
import io
import json
import logging
import shutil
import subprocess
import zipfile
from inspect import Parameter, signature
from pathlib import Path

import pytest

from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.export.manufacturing import (
    ManufacturingConfig,
    ManufacturingPackage,
    ManufacturingResult,
    _build_manifest,
    _create_project_zip,
    _sha256_file,
    verify_manifest,
)
from kicad_tools.export.preflight import PreflightChecker, PreflightConfig, PreflightResult


@pytest.fixture
def local_symbol_project(tmp_path):
    """A real schematic with a generated local symbol, independent of stock libraries."""
    from kicad_tools.schematic.models.schematic import Schematic

    project = tmp_path / "project"
    project.mkdir()
    pcb = project / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    sch = Schematic(title="Portable symbols")
    sch.add_pwr_symbol("VMOTOR", x=100, y=100)
    sch.write(project / "board.kicad_sch")
    (project / "board.kicad_pro").write_text("{}")
    return pcb


class TestSha256File:
    """Tests for _sha256_file helper."""

    def test_known_content(self, tmp_path):
        f = tmp_path / "hello.txt"
        f.write_text("hello\n")
        digest = _sha256_file(f)
        # sha256("hello\n") is a well-known value
        assert len(digest) == 64
        assert digest == "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03"

    def test_empty_file(self, tmp_path):
        f = tmp_path / "empty.txt"
        f.write_bytes(b"")
        digest = _sha256_file(f)
        assert len(digest) == 64


class TestCreateProjectZipInventory:
    """Issue #8752: zip inventory matches readiness (own stem + sheet hierarchy)."""

    @staticmethod
    def _names(pcb, tmp_path, **kw):
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        with zipfile.ZipFile(_create_project_zip(pcb, out, **kw)) as zf:
            return set(zf.namelist())

    def test_sibling_variant_and_backup_excluded(self, tmp_path):
        for stem in ("a", "b"):
            (tmp_path / f"{stem}.kicad_pcb").write_text("(kicad_pcb)")
            (tmp_path / f"{stem}.kicad_pro").write_text("{}")
            (tmp_path / f"{stem}.kicad_sch").write_text("(kicad_sch)")
        (tmp_path / "a_backup_1.kicad_sch").write_text("(kicad_sch)")
        names = self._names(tmp_path / "a.kicad_pcb", tmp_path)
        assert {"a.kicad_pcb", "a.kicad_pro", "a.kicad_sch"} <= names
        assert not any(n.startswith("b.") or "_backup_" in n for n in names)

    def test_routed_pcb_and_subsheets(self, tmp_path):
        (tmp_path / "board_routed.kicad_pcb").write_text("(kicad_pcb)")
        (tmp_path / "board.kicad_sch").write_text(
            '(kicad_sch (sheet (property "Sheetfile" "sub/power.kicad_sch")'
            ' (property "Sheetfile" "../outside.kicad_sch")))'
        )
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "power.kicad_sch").write_text(
            '(kicad_sch (sheet (property "Sheetfile" "../board.kicad_sch")))'
        )  # cycle
        (tmp_path.parent / "outside.kicad_sch").write_text("(kicad_sch)")
        (tmp_path / "other.kicad_sch").write_text("(kicad_sch)")
        names = self._names(tmp_path / "board_routed.kicad_pcb", tmp_path)
        assert "board.kicad_sch" in names and "sub/power.kicad_sch" in names
        assert "other.kicad_sch" not in names
        assert not any("outside" in n for n in names)

    def test_ambiguous_schematic_includes_none(self, tmp_path, caplog):
        (tmp_path / "a.kicad_pcb").write_text("(kicad_pcb)")
        (tmp_path / "x.kicad_sch").write_text("(kicad_sch)")
        (tmp_path / "y.kicad_sch").write_text("(kicad_sch)")
        with caplog.at_level(logging.WARNING):
            names = self._names(tmp_path / "a.kicad_pcb", tmp_path)
        assert names == {"a.kicad_pcb"}
        assert "no schematics" in caplog.text

    def test_explicit_schematic_preferred(self, tmp_path):
        (tmp_path / "a.kicad_pcb").write_text("(kicad_pcb)")
        (tmp_path / "x.kicad_sch").write_text("(kicad_sch)")
        (tmp_path / "y.kicad_sch").write_text("(kicad_sch)")
        names = self._names(
            tmp_path / "a.kicad_pcb", tmp_path, schematic_path=tmp_path / "y.kicad_sch"
        )
        assert names == {"y.kicad_pcb", "y.kicad_sch", "VERSION.md"}


class TestCreateProjectZip:
    """Tests for _create_project_zip."""

    def test_routed_rules_survive_relocation_and_are_hash_bound(self, tmp_path):
        project = tmp_path / "source"
        project.mkdir()
        pcb = project / "board_routed.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        pcb.with_suffix(".kicad_pro").write_text("{}")
        rules = b'(version 1)\n(rule "Authored HV" (constraint clearance (min 2mm)))\n'
        pcb.with_suffix(".kicad_dru").write_bytes(rules)
        (project / "board.kicad_dru").write_text("unrouted rules")
        (project / "other.kicad_dru").write_text("unrelated rules")
        source_bytes = {p.name: p.read_bytes() for p in project.iterdir()}
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        archive = _create_project_zip(pcb, bundle)
        result = ManufacturingResult(output_dir=bundle, project_zip_path=archive)
        manifest = bundle / "manifest.json"
        manifest.write_text(json.dumps(_build_manifest(result, pcb, "jlcpcb")))
        assert {p.name: p.read_bytes() for p in project.iterdir()} == source_bytes

        relocated = tmp_path / "recipient"
        shutil.copytree(bundle, relocated)
        shutil.rmtree(project)
        shutil.rmtree(bundle)
        with zipfile.ZipFile(relocated / archive.name) as zf:
            members = {name: zf.read(name) for name in zf.namelist()}
        assert members["board_routed.kicad_dru"] == rules
        assert "board.kicad_dru" not in members
        assert "other.kicad_dru" not in members
        assert verify_manifest(relocated / manifest.name) == []

        members["board_routed.kicad_dru"] = rules.replace(b"2mm", b"1mm")
        with zipfile.ZipFile(relocated / archive.name, "w") as zf:
            for name, contents in members.items():
                zf.writestr(name, contents)
        assert any(
            "sha256 mismatch" in error for error in verify_manifest(relocated / manifest.name)
        )

    def test_creates_zip_with_kicad_files(self, tmp_path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "board.kicad_pcb").write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        (project_dir / "board.kicad_pro").write_text("{}")

        out_dir = tmp_path / "output"
        out_dir.mkdir()

        zip_path = _create_project_zip(project_dir / "board.kicad_pcb", out_dir)

        assert zip_path.exists()
        assert zip_path.name == "kicad_project.zip"

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            assert "board.kicad_pcb" in names
            assert "board.kicad_sch" in names
            assert "board.kicad_pro" in names

    def test_excludes_non_kicad_files(self, tmp_path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "board.kicad_pcb").write_text("(kicad_pcb)")
        (project_dir / "notes.txt").write_text("some notes")
        (project_dir / "README.md").write_text("readme")

        out_dir = tmp_path / "output"
        out_dir.mkdir()

        zip_path = _create_project_zip(project_dir / "board.kicad_pcb", out_dir)

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            assert "board.kicad_pcb" in names
            assert "notes.txt" not in names
            assert "README.md" not in names

    def test_no_kicad_files_raises(self, tmp_path):
        project_dir = tmp_path / "empty_project"
        project_dir.mkdir()

        out_dir = tmp_path / "output"
        out_dir.mkdir()

        # Create a dummy .txt file only
        (project_dir / "notes.txt").write_text("nope")

        with pytest.raises(FileNotFoundError, match="No KiCad project files"):
            _create_project_zip(project_dir / "fake.kicad_pcb", out_dir)

    def test_custom_zip_name(self, tmp_path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "board.kicad_pcb").write_text("(kicad_pcb)")

        out_dir = tmp_path / "output"
        out_dir.mkdir()

        zip_path = _create_project_zip(project_dir / "board.kicad_pcb", out_dir, "my_project.zip")
        assert zip_path.name == "my_project.zip"

    @pytest.mark.parametrize("prefix", ["", "${KIPRJMOD}/"])
    def test_local_symbols_preserve_paths_and_deduplicate(
        self, local_symbol_project, tmp_path, prefix
    ):
        pcb = local_symbol_project
        project = pcb.parent
        nested = project / "symbols" / "nested"
        nested.mkdir(parents=True)
        source = project / "kicad_tools_pwr.kicad_sym"
        shutil.copyfile(source, nested / "power.kicad_sym")
        table = project / "sym-lib-table"
        table.write_text(
            "(sym_lib_table (version 7)"
            '(lib (name "direct") (type "KiCad") (uri "${KIPRJMOD}/kicad_tools_pwr.kicad_sym"))'
            f'(lib (name "kicad_tools_pwr") (type "KiCad") (uri "{prefix}symbols/nested/power.kicad_sym"))'
            f'(lib (name "alias") (type "KiCad") (uri "{prefix}symbols/nested/power.kicad_sym")))'
        )
        (project / "other.kicad_pcb").write_text("(kicad_pcb)")
        (project / "board_backup_old.kicad_sch").write_text("(kicad_sch)")
        archive = _create_project_zip(pcb, tmp_path)
        with zipfile.ZipFile(archive) as zf:
            assert set(zf.namelist()) == {
                "board.kicad_pcb",
                "board.kicad_sch",
                "board.kicad_pro",
                "sym-lib-table",
                "kicad_tools_pwr.kicad_sym",
                "symbols/nested/power.kicad_sym",
            }
            assert len(zf.namelist()) == len(set(zf.namelist()))
            extracted = tmp_path / "extracted"
            zf.extractall(extracted)
        assert (extracted / "symbols/nested/power.kicad_sym").read_bytes() == source.read_bytes()
        assert (extracted / "sym-lib-table").read_bytes() == table.read_bytes()

    @pytest.mark.parametrize(
        "uri",
        [
            "${KIPRJMOD}/missing.kicad_sym",
            "../outside.kicad_sym",
            "/tmp/outside.kicad_sym",
            "C:/outside.kicad_sym",
            "${KICAD10_SYMBOL_DIR}/Device.kicad_sym",
            "https://example.com/a.kicad_sym",
        ],
    )
    def test_missing_or_nonportable_library_fails_before_zip(
        self, local_symbol_project, tmp_path, uri
    ):
        pcb = local_symbol_project
        (pcb.parent / "sym-lib-table").write_text(
            f'(sym_lib_table (lib (name "test") (type "KiCad") (uri "{uri}")))'
        )
        with pytest.raises((ValueError, FileNotFoundError), match="symbol library 'test'"):
            _create_project_zip(pcb, tmp_path)
        assert not (tmp_path / "kicad_project.zip").exists()

    @pytest.mark.parametrize(
        "table", ["(sym_lib_table", "(wrong)", '(sym_lib_table (lib (name "bad")))']
    )
    def test_malformed_table(self, local_symbol_project, tmp_path, table):
        pcb = local_symbol_project
        (pcb.parent / "sym-lib-table").write_text(table)
        with pytest.raises(ValueError, match="sym-lib-table|symbol library"):
            _create_project_zip(pcb, tmp_path)

    def test_external_symlink_is_not_packaged(self, local_symbol_project, tmp_path):
        pcb = local_symbol_project
        library = pcb.parent / "kicad_tools_pwr.kicad_sym"
        outside = tmp_path / "outside.kicad_sym"
        library.rename(outside)
        library.symlink_to(outside)
        with pytest.raises(ValueError, match="resolves outside project"):
            _create_project_zip(pcb, tmp_path)

    def test_native_erc_library_resolution_survives_extraction(
        self, local_symbol_project, tmp_path
    ):
        from kicad_tools.cli.runner import find_kicad_cli

        cli = find_kicad_cli()
        if cli is None:
            pytest.skip("kicad-cli not installed")
        pcb = local_symbol_project
        # Exercise a real nested dependency, not just ZIP member presence.
        project = pcb.parent
        (project / "symbols").mkdir()
        (project / "kicad_tools_pwr.kicad_sym").rename(project / "symbols/power.kicad_sym")
        table = project / "sym-lib-table"
        table.write_text(
            table.read_text().replace("/kicad_tools_pwr.kicad_sym", "/symbols/power.kicad_sym")
        )

        def library_findings(schematic, name):
            report = tmp_path / f"{name}.json"
            process = subprocess.run(
                [
                    str(cli),
                    "sch",
                    "erc",
                    "--format",
                    "json",
                    "--severity-all",
                    "--output",
                    str(report),
                    str(schematic),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert process.returncode == 0, process.stderr
            data = json.loads(report.read_text())
            return [
                v
                for sheet in data["sheets"]
                for v in sheet["violations"]
                if v["type"] == "lib_symbol_issues"
            ]

        assert library_findings(project / "board.kicad_sch", "original") == []
        archive = _create_project_zip(pcb, tmp_path)
        extracted = tmp_path / "extracted"
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(extracted)
        assert library_findings(extracted / "board.kicad_sch", "extracted") == []
        # Positive control: this native invocation detects the original omission.
        (extracted / "sym-lib-table").unlink()
        assert library_findings(extracted / "board.kicad_sch", "missing")


class TestManufacturingConfig:
    """Tests for ManufacturingConfig defaults."""

    def test_defaults(self):
        config = ManufacturingConfig()
        assert config.include_report is True
        assert config.include_project_zip is True
        assert config.include_manifest is True
        assert config.project_zip_name == "kicad_project.zip"
        assert config.manifest_name == "manifest.json"

    def test_inherits_assembly_config(self):
        config = ManufacturingConfig()
        # These come from AssemblyConfig
        assert config.include_bom is True
        assert config.include_pnp is True
        assert config.include_gerbers is True

    def test_override_flags(self):
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
        )
        assert config.include_report is False
        assert config.include_project_zip is False


class TestManufacturingResult:
    """Tests for ManufacturingResult dataclass."""

    def test_success_when_no_errors(self, tmp_path):
        result = ManufacturingResult(output_dir=tmp_path)
        assert result.success is True

    def test_failure_when_errors(self, tmp_path):
        result = ManufacturingResult(
            output_dir=tmp_path,
            errors=["something broke"],
        )
        assert result.success is False

    def test_all_files_empty_when_nothing_generated(self, tmp_path):
        result = ManufacturingResult(output_dir=tmp_path)
        assert result.all_files == []

    def test_existing_positional_results_and_simulation_share_the_manifest(self, tmp_path):
        purchasing = tmp_path / "purchasing.json"
        declaration = tmp_path / "simulation" / "declaration.json"
        declaration.parent.mkdir()
        purchasing.write_text("[]")
        declaration.write_text("{}")
        clearance = {"minimum_clearance_mm": 0.4}
        reviewed = {"pcb_sha256": "1" * 64}
        simulation = {"cases": []}
        # The original positional layout extends through reviewed_copper on main.
        result = ManufacturingResult(
            tmp_path,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            [],
            [],
            [],
            [],
            [],
            None,
            None,
            None,
            None,
            clearance,
            purchasing,
            ["front panel gasket"],
            reviewed,
            simulation=simulation,
            simulation_paths=[declaration],
        )
        assert result.reinforcement_clearance == clearance
        assert result.purchasing_path == purchasing
        assert result.purchasing_pending == ["front panel gasket"]
        assert set(result.all_files) == {purchasing, declaration}
        manifest = _build_manifest(result, tmp_path / "board.kicad_pcb", "jlcpcb")
        assert manifest["reviewed_copper"] == reviewed
        assert manifest["simulation"] == simulation
        assert set(manifest["files"]) == {"purchasing.json", "simulation/declaration.json"}

    def test_all_files_includes_everything(self, tmp_path):
        from kicad_tools.export.assembly import AssemblyPackageResult

        result = ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(
                output_dir=tmp_path,
                bom_path=tmp_path / "bom.csv",
                pnp_path=tmp_path / "cpl.csv",
                gerber_path=tmp_path / "gerbers.zip",
            ),
            report_path=tmp_path / "report.md",
            project_zip_path=tmp_path / "project.zip",
            readme_path=tmp_path / "README.txt",
            manifest_path=tmp_path / "manifest.json",
        )
        files = result.all_files
        assert len(files) == 7

    def test_str_representation(self, tmp_path):
        result = ManufacturingResult(
            output_dir=tmp_path,
            manifest_path=tmp_path / "manifest.json",
        )
        text = str(result)
        assert "Manufacturing Package" in text
        assert "Manifest" in text


class TestBuildManifest:
    """Tests for _build_manifest helper."""

    def test_manifest_structure(self, tmp_path):
        # Create some files
        bom = tmp_path / "bom.csv"
        bom.write_text("Comment,Designator\n")

        from kicad_tools.export.assembly import AssemblyPackageResult

        result = ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(
                output_dir=tmp_path,
                bom_path=bom,
            ),
        )

        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        assert manifest["version"] == "1.0"
        assert "kicad_tools_version" in manifest
        assert "generated_at" in manifest
        assert manifest["manufacturer"] == "jlcpcb"
        assert "bom.csv" in manifest["files"]
        assert "sha256" in manifest["files"]["bom.csv"]
        assert "size" in manifest["files"]["bom.csv"]
        assert manifest["board"]["name"] == "board"

    def test_manifest_checksums_are_correct(self, tmp_path):
        f = tmp_path / "test.csv"
        f.write_text("data\n")

        from kicad_tools.export.assembly import AssemblyPackageResult

        result = ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(
                output_dir=tmp_path,
                bom_path=f,
            ),
        )

        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        expected_sha = _sha256_file(f)
        assert manifest["files"]["test.csv"]["sha256"] == expected_sha
        assert manifest["files"]["test.csv"]["size"] == f.stat().st_size

    def _bundle_with_subdirs(self, tmp_path):
        """Build a result mirroring a real bundle: gerbers/ and images/."""
        from kicad_tools.export.assembly import AssemblyPackageResult

        bom = tmp_path / "bom.csv"
        bom.write_text("Comment,Designator\n")

        gerber_dir = tmp_path / "gerbers"
        gerber_dir.mkdir()
        gerbers = gerber_dir / "gerbers.zip"
        gerbers.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

        image_dir = tmp_path / "images"
        image_dir.mkdir()
        images = []
        for name in ("assembly.png", "pcb_front.png"):
            p = image_dir / name
            p.write_bytes(b"\x89PNG\r\n\x1a\n")
            images.append(p)

        return ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(
                output_dir=tmp_path,
                bom_path=bom,
                gerber_path=gerbers,
            ),
            image_paths=images,
        )

    def test_subdirectory_artifacts_keyed_by_relative_path(self, tmp_path):
        """Artifacts in subdirectories are keyed by bundle-relative path (#4590)."""
        result = self._bundle_with_subdirs(tmp_path)
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        assert set(manifest["files"]) == {
            "bom.csv",
            "gerbers/gerbers.zip",
            "images/assembly.png",
            "images/pcb_front.png",
        }
        # The old basename keys must be gone.
        assert "gerbers.zip" not in manifest["files"]
        assert "assembly.png" not in manifest["files"]

    def test_every_manifest_key_resolves_at_bundle_root(self, tmp_path):
        """`bundle_dir / key` resolves every entry -- no rglob needed (#4590)."""
        result = self._bundle_with_subdirs(tmp_path)
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        unresolvable = [k for k in manifest["files"] if not (tmp_path / k).exists()]
        assert unresolvable == []

    def test_manifest_keys_use_posix_separators(self, tmp_path):
        """Keys are POSIX-separated so the manifest is platform-stable (#3529)."""
        result = self._bundle_with_subdirs(tmp_path)
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        assert all("\\" not in key for key in manifest["files"])
        assert "gerbers/gerbers.zip" in manifest["files"]

    def test_relative_output_dir_still_resolves(self, tmp_path, monkeypatch):
        """A relative output_dir (e.g. `-o ./out`) still yields relative keys."""
        monkeypatch.chdir(tmp_path)
        out = tmp_path / "out"
        out.mkdir()
        result = self._bundle_with_subdirs(out)
        result.output_dir = Path("./out")

        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        assert "gerbers/gerbers.zip" in manifest["files"]
        assert [k for k in manifest["files"] if not (out / k).exists()] == []

    def test_artifact_outside_bundle_falls_back_to_basename(self, tmp_path):
        """A path outside output_dir degrades to the basename, never raises."""
        from kicad_tools.export.assembly import AssemblyPackageResult

        bundle = tmp_path / "bundle"
        bundle.mkdir()
        inside = bundle / "bom.csv"
        inside.write_text("Comment,Designator\n")

        outside = tmp_path / "stray.zip"
        outside.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

        result = ManufacturingResult(
            output_dir=bundle,
            assembly_result=AssemblyPackageResult(
                output_dir=bundle,
                bom_path=inside,
                gerber_path=outside,
            ),
        )

        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        assert set(manifest["files"]) == {"bom.csv", "stray.zip"}
        assert manifest["files"]["stray.zip"]["size"] == outside.stat().st_size


class TestFabricationProcessBinding:
    """Issue #5009: exported bundles bind the selected via-in-pad process.

    ``_resolve_fabrication_process`` mirrors ``_write_drc_constraints``'s
    profile/layer-config resolution, but looks up
    ``DesignRules.via_in_pad_process_id`` in the shared
    ``FABRICATION_PROCESSES`` registry.  The resulting dict (or ``None``)
    should flow into both ``manifest.json`` (machine-readable) and
    ``README.txt`` (human-readable ordering instructions).
    """

    def test_resolve_declared_process_for_eligible_layer_count(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer="jlcpcb-tier1")
        result = ManufacturingResult(output_dir=tmp_path)

        pkg._detect_layer_config = lambda: (4, 1.0)
        pkg._resolve_fabrication_process(result)

        assert result.fabrication_process is not None
        assert result.fabrication_process["process_id"] == "jlcpcb-tier1-pofv-4l"
        assert "ordering_instructions" in result.fabrication_process

    def test_resolve_none_for_two_layer_jlcpcb_tier1(self, tmp_path):
        """jlcpcb-tier1's 2-layer configs carry no via-in-pad process (#5009)."""
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer="jlcpcb-tier1")
        result = ManufacturingResult(output_dir=tmp_path)

        pkg._detect_layer_config = lambda: (2, 1.0)
        pkg._resolve_fabrication_process(result)

        assert result.fabrication_process is None

    def test_resolve_none_for_manufacturer_without_via_in_pad(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer="jlcpcb")
        result = ManufacturingResult(output_dir=tmp_path)

        pkg._resolve_fabrication_process(result)

        assert result.fabrication_process is None

    def test_resolve_swallows_unknown_manufacturer(self, tmp_path):
        """An unresolvable profile must not raise -- resolution is best-effort."""
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer="not-a-real-manufacturer")
        result = ManufacturingResult(output_dir=tmp_path)

        pkg._resolve_fabrication_process(result)

        assert result.fabrication_process is None

    def test_build_manifest_includes_fabrication_process_when_present(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        result = ManufacturingResult(
            output_dir=tmp_path,
            fabrication_process={"process_id": "jlcpcb-tier1-pofv-4l", "name": "POFV"},
        )

        manifest = _build_manifest(result, pcb_path, "jlcpcb-tier1")

        assert manifest["fabrication_process"] == {
            "process_id": "jlcpcb-tier1-pofv-4l",
            "name": "POFV",
        }

    def test_build_manifest_omits_fabrication_process_when_absent(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        result = ManufacturingResult(output_dir=tmp_path)

        manifest = _build_manifest(result, pcb_path, "jlcpcb")

        assert "fabrication_process" not in manifest

    def test_readme_surfaces_ordering_instructions_when_process_present(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer="jlcpcb-tier1")
        result = ManufacturingResult(
            output_dir=tmp_path,
            fabrication_process={
                "process_id": "jlcpcb-tier1-pofv-4l",
                "name": "JLCPCB Capability Plus -- POFV, 4+ layer",
                "ordering_instructions": (
                    "Order the JLCPCB Capability Plus -- POFV, 4+ layer process."
                ),
            },
        )

        pkg._generate_readme(tmp_path, result)

        text = result.readme_path.read_text()
        assert "Fabrication process requirements" in text
        assert "Order the JLCPCB Capability Plus -- POFV, 4+ layer process." in text

    def test_readme_omits_fabrication_section_when_absent(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")
        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer="jlcpcb")
        result = ManufacturingResult(output_dir=tmp_path)

        pkg._generate_readme(tmp_path, result)

        text = result.readme_path.read_text()
        assert "Fabrication process requirements" not in text


class TestManufacturingPackageDryRun:
    """Tests for ManufacturingPackage dry run mode."""

    def test_dry_run_creates_no_files(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        out_dir = tmp_path / "output"

        pkg = ManufacturingPackage(
            pcb_path=pcb_path,
            manufacturer="jlcpcb",
        )
        result = pkg.export(out_dir, dry_run=True)

        # output dir should NOT have been created
        assert not out_dir.exists()

        # But result should list expected files
        assert result.assembly_result is not None
        assert result.assembly_result.bom_path is not None
        assert result.assembly_result.pnp_path is not None
        assert result.manifest_path is not None
        assert result.project_zip_path is not None

    def test_dry_run_respects_no_flags(self, tmp_path):
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        config = ManufacturingConfig(
            include_bom=False,
            include_report=False,
            include_project_zip=False,
        )

        pkg = ManufacturingPackage(
            pcb_path=pcb_path,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "out", dry_run=True)

        assert result.assembly_result.bom_path is None
        assert result.report_path is None
        assert result.project_zip_path is None

    @pytest.mark.parametrize(
        "spelling,expected",
        [
            ("jlcpcb", "jlcpcb"),
            ("jlc", "jlc"),
            ("JLC", "jlc"),
            (" JLC ", "jlc"),
            ("\tJLC\n", "jlc"),
        ],
    )
    def test_manufacturer_is_stripped_and_lowercased(self, tmp_path, spelling, expected):
        """Surrounding whitespace never becomes part of the recorded identity (Issue #11125)."""
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer=spelling)

        assert pkg.manufacturer == expected

    def test_dry_run_padded_manufacturer_reports_the_unpadded_paths(self, tmp_path):
        """A padded ``--mfr`` leaves no whitespace in the reported BOM/CPL names."""
        pcb_path = tmp_path / "board.kicad_pcb"
        pcb_path.write_text("(kicad_pcb)")

        def paths(manufacturer):
            pkg = ManufacturingPackage(pcb_path=pcb_path, manufacturer=manufacturer)
            result = pkg.export(tmp_path / "out", dry_run=True)
            assert result.success, result.errors
            return result.assembly_result.bom_path, result.assembly_result.pnp_path

        padded = paths(" JLC ")

        for path in padded:
            assert path is not None
            assert path.name == path.name.strip()
        assert padded == paths("jlc")


class TestManufacturingPackageExport:
    """Tests for ManufacturingPackage.export (integration-level).

    These tests mock the assembly pipeline (which needs kicad-cli + real PCBs)
    but exercise the project ZIP and manifest logic for real.
    """

    def test_project_zip_and_manifest(self, tmp_path, monkeypatch, local_symbol_project):
        """Test that project ZIP and manifest are generated correctly."""
        # Create a minimal project directory
        pcb = local_symbol_project
        custom_rule = '(rule "Authored HV" (constraint clearance (min 2mm)))'
        pcb.with_suffix(".kicad_dru").write_text(f"(version 1)\n{custom_rule}\n")

        out_dir = tmp_path / "output"

        # Patch AssemblyPackage.export to avoid needing kicad-cli
        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            return assembly.AssemblyPackageResult(
                output_dir=od,
                bom_path=bom_path,
            )

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,  # skip report to avoid needing kicad-cli
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(out_dir)

        # Should succeed
        assert result.success, f"Errors: {result.errors}"

        # BOM should exist
        assert result.assembly_result is not None
        assert result.assembly_result.bom_path is not None
        assert result.assembly_result.bom_path.exists()

        # Project ZIP should exist
        assert result.project_zip_path is not None
        assert result.project_zip_path.exists()
        with zipfile.ZipFile(result.project_zip_path, "r") as zf:
            assert "board.kicad_pcb" in zf.namelist()
            assert "board.kicad_sch" in zf.namelist()
            assert "board.kicad_pro" in zf.namelist()
            packaged_rules = zf.read("board.kicad_dru")
            assert custom_rule.encode() in packaged_rules
            assert b"Silk" in packaged_rules
            assert packaged_rules == pcb.with_suffix(".kicad_dru").read_bytes()
            assert "sym-lib-table" in zf.namelist()
            assert "kicad_tools_pwr.kicad_sym" in zf.namelist()

        # Manifest should exist
        assert result.manifest_path is not None
        assert result.manifest_path.exists()

        manifest = json.loads(result.manifest_path.read_text())
        assert manifest["version"] == "1.0"
        assert manifest["manufacturer"] == "jlcpcb"
        assert "bom_jlcpcb.csv" in manifest["files"]
        assert "kicad_project.zip" in manifest["files"]
        # Manifest should not list itself (it's written after the manifest is built)
        # Actually, since we call _build_manifest before writing manifest, the manifest
        # file doesn't exist yet, so it won't be in the files dict -- but it IS added
        # to result.manifest_path AFTER writing. So let's just verify checksums.
        bom_sha = manifest["files"]["bom_jlcpcb.csv"]["sha256"]
        assert bom_sha == _sha256_file(result.assembly_result.bom_path)
        zip_info = manifest["files"]["kicad_project.zip"]
        assert zip_info["sha256"] == _sha256_file(result.project_zip_path)
        assert zip_info["size"] == result.project_zip_path.stat().st_size

    def test_symbol_dependency_error_marks_export_failed(self, local_symbol_project, tmp_path):
        pcb = local_symbol_project
        (pcb.parent / "kicad_tools_pwr.kicad_sym").unlink()
        package = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb")
        result = ManufacturingResult(output_dir=tmp_path)
        package._generate_project_zip(tmp_path, result)
        assert not result.success
        assert result.project_zip_path is None
        assert "Missing project symbol library" in result.errors[0]

    def test_no_report_flag(self, tmp_path, monkeypatch):
        """Test that --no-report skips report generation."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "out")

        assert result.report_path is None

    def test_preflight_failure_proceeds_by_default(self, tmp_path, monkeypatch):
        """Preflight FAIL should NOT block export when strict_preflight is False (default)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        assembly_called = {"value": False}

        def fake_assembly_export(self, output_dir=None):
            assembly_called["value"] = True
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            return assembly.AssemblyPackageResult(
                output_dir=od,
                bom_path=bom_path,
            )

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        # Mock preflight to return a FAIL result
        fail_results = [
            PreflightResult(name="board_outline", status="FAIL", message="No board outline found"),
            PreflightResult(name="bom_pcb_match", status="OK", message="All BOM components placed"),
        ]
        monkeypatch.setattr(PreflightChecker, "run_all", lambda self: fail_results)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            # strict_preflight defaults to False
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        result = pkg.export(tmp_path / "out")

        # Export should have proceeded
        assert assembly_called["value"], "Assembly generation should have been called"
        assert result.assembly_result is not None
        assert result.assembly_result.bom_path is not None

        # Preflight failures should appear as warnings, not errors
        assert len(result.warnings) == 1
        assert "board_outline" in result.warnings[0]
        assert result.success, f"Unexpected errors: {result.errors}"

        # Preflight results should still be recorded
        assert len(result.preflight_results) == 2

    def test_strict_preflight_blocks_export(self, tmp_path, monkeypatch):
        """Preflight FAIL should block export when strict_preflight is True."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        assembly_called = {"value": False}

        def fake_assembly_export(self, output_dir=None):
            assembly_called["value"] = True
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        # Mock preflight to return a FAIL result
        fail_results = [
            PreflightResult(
                name="board_outline",
                status="FAIL",
                message="No board outline found",
                details="Expected Edge.Cuts layer",
            ),
        ]
        monkeypatch.setattr(PreflightChecker, "run_all", lambda self: fail_results)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            strict_preflight=True,
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        out_dir = tmp_path / "out"
        result = pkg.export(out_dir)

        # Export should NOT have proceeded
        assert not assembly_called["value"], "Assembly generation should NOT have been called"
        assert not result.success
        assert len(result.errors) == 1
        assert "board_outline" in result.errors[0]
        assert "Expected Edge.Cuts layer" in result.errors[0]

        # Output directory should not exist
        assert not out_dir.exists()

    def test_unbuildable_bom_blocks_export_by_default(self, tmp_path, monkeypatch):
        """A bom_pcb_match FAIL (schematic-only refs) blocks export even
        when strict_preflight is False.

        Issue #2729: an unbuildable BOM (BOM references parts with no PCB
        footprint) is treated as a hard failure independently of
        strict_preflight so the pipeline cannot accidentally ship a
        manufacturing package the fab cannot build.
        """
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        assembly_called = {"value": False}

        def fake_assembly_export(self, output_dir=None):
            assembly_called["value"] = True
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        # Mock preflight: bom_pcb_match FAIL (sch refs missing on PCB)
        fail_results = [
            PreflightResult(
                name="bom_pcb_match",
                status="FAIL",
                message="BOM/PCB reference mismatch",
                details="36 in BOM but not on PCB: U1, U2, U3",
            ),
        ]
        monkeypatch.setattr(PreflightChecker, "run_all", lambda self: fail_results)

        # strict_preflight defaults to False, but block_on_unbuildable_bom
        # defaults to True
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        out_dir = tmp_path / "out"
        result = pkg.export(out_dir)

        # Export should NOT have proceeded
        assert not assembly_called["value"]
        assert not result.success
        assert len(result.errors) == 1
        assert "bom_pcb_match" in result.errors[0]
        # No bom_jlcpcb.csv written
        assert not out_dir.exists() or not (out_dir / "bom_jlcpcb.csv").exists()

    def test_unbuildable_bom_allowed_when_flag_disabled(self, tmp_path, monkeypatch):
        """With block_on_unbuildable_bom=False (--allow-unbuildable-bom),
        the export proceeds and the failure is recorded as a warning.
        """
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        assembly_called = {"value": False}

        def fake_assembly_export(self, output_dir=None):
            assembly_called["value"] = True
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        fail_results = [
            PreflightResult(
                name="bom_pcb_match",
                status="FAIL",
                message="BOM/PCB reference mismatch",
                details="36 in BOM but not on PCB: U1, U2, U3",
            ),
        ]
        monkeypatch.setattr(PreflightChecker, "run_all", lambda self: fail_results)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            block_on_unbuildable_bom=False,
        )
        pkg = ManufacturingPackage(
            pcb_path=pcb,
            manufacturer="jlcpcb",
            config=config,
        )
        out_dir = tmp_path / "out"
        result = pkg.export(out_dir)

        # Export proceeds
        assert assembly_called["value"]
        # Failure recorded as warning, not error
        assert any("bom_pcb_match" in w for w in result.warnings)
        assert result.success


class TestLatestReportOnly:
    """Tests for the latest_report_only flattening feature."""

    def _setup_project(self, tmp_path):
        """Create a minimal project directory and return pcb path."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        sch = project_dir / "board.kicad_sch"
        sch.write_text("(kicad_sch)")
        return pcb

    def _fake_report_generate(self, out_dir, version_num):
        """Simulate report generation by creating a vN/ directory with report.md."""
        version_dir = out_dir / f"v{version_num}"
        version_dir.mkdir(parents=True, exist_ok=True)
        data_dir = version_dir / "data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "board_summary.json").write_text('{"layer_count": 2}')
        (version_dir / "report.md").write_text(f"# Report v{version_num}\n")
        (version_dir / "metadata.json").write_text('{"version": ' + str(version_num) + "}\n")
        return version_dir / "report.md"

    def test_flatten_latest_report(self, tmp_path, monkeypatch):
        """With latest_report_only=True, report.md is promoted to package root."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        # Pre-create versioned directories to simulate prior exports
        out_dir.mkdir(parents=True, exist_ok=True)
        self._fake_report_generate(out_dir, 1)
        self._fake_report_generate(out_dir, 2)

        # Mock _generate_report to create v3 (the latest)
        def fake_generate_report(self_pkg, od, result):
            report_path = self._fake_report_generate(od, 3)
            result.report_path = report_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(out_dir)

        # report.md should be promoted to the package root
        assert (out_dir / "report.md").exists()
        assert "v3" in (out_dir / "report.md").read_text()

        # No report/ subdirectory should remain (artifacts discarded by default)
        assert not (out_dir / "report").exists()

        # No .build/ directory without keep_build_artifacts
        assert not (out_dir / ".build").exists()

        # No vN/ directories should remain
        import re

        for child in out_dir.iterdir():
            if child.is_dir():
                assert not re.fullmatch(r"v\d+", child.name), (
                    f"Version directory {child.name} should have been removed"
                )

        # result.report_path should point to the root-level file
        assert result.report_path == out_dir / "report.md"

    def test_latest_only_false_preserves_version_dirs(self, tmp_path, monkeypatch):
        """With latest_report_only=False (default), vN/ directories are preserved."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        out_dir.mkdir(parents=True, exist_ok=True)
        self._fake_report_generate(out_dir, 1)

        def fake_generate_report(self_pkg, od, result):
            report_path = self._fake_report_generate(od, 2)
            result.report_path = report_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        pkg.export(out_dir)

        # Version directories should remain
        assert (out_dir / "v1").exists()
        assert (out_dir / "v2").exists()

        # No report/ directory should have been created
        assert not (out_dir / "report").exists()

    def test_latest_only_with_no_report(self, tmp_path, monkeypatch):
        """latest_report_only=True with include_report=False should not fail."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(out_dir)

        # Should succeed without errors
        assert result.success
        # No report/ or vN/ directories
        assert not (out_dir / "report").exists()

    def test_latest_only_fresh_project_single_version(self, tmp_path, monkeypatch):
        """On a fresh project, latest_report_only promotes v1/report.md to root."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        def fake_generate_report(self_pkg, od, result):
            report_path = self._fake_report_generate(od, 1)
            result.report_path = report_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        pkg.export(out_dir)

        # report.md should be promoted to root with v1 content
        assert (out_dir / "report.md").exists()
        assert "v1" in (out_dir / "report.md").read_text()

        # v1/ should be removed
        assert not (out_dir / "v1").exists()

        # No report/ subdirectory
        assert not (out_dir / "report").exists()

    def test_config_default_latest_report_only(self):
        """latest_report_only defaults to True."""
        config = ManufacturingConfig()
        assert config.latest_report_only is True

    def test_config_default_keep_build_artifacts(self):
        """keep_build_artifacts defaults to False."""
        config = ManufacturingConfig()
        assert config.keep_build_artifacts is False

    def test_keep_build_artifacts_preserves_intermediates(self, tmp_path, monkeypatch):
        """With keep_build_artifacts=True, .build/report/ contains build files."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        out_dir.mkdir(parents=True, exist_ok=True)

        def fake_generate_report(self_pkg, od, result):
            report_path = self._fake_report_generate(od, 1)
            result.report_path = report_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=True,
            keep_build_artifacts=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(out_dir)

        # report.md should be promoted to root
        assert (out_dir / "report.md").exists()
        assert result.report_path == out_dir / "report.md"

        # .build/report/ should contain the build artifacts
        build_report = out_dir / ".build" / "report"
        assert build_report.exists()
        assert (build_report / "report.md").exists()
        assert (build_report / "data" / "board_summary.json").exists()
        assert (build_report / "metadata.json").exists()

        # No report/ or vN/ directories
        assert not (out_dir / "report").exists()
        assert not (out_dir / "v1").exists()

    def test_pdf_promoted_over_md(self, tmp_path, monkeypatch):
        """When report.pdf exists, it is promoted to root instead of report.md."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        out_dir.mkdir(parents=True, exist_ok=True)

        def fake_generate_report(self_pkg, od, result):
            # Create both MD and PDF in v1/
            report_path = self._fake_report_generate(od, 1)
            pdf_path = report_path.with_suffix(".pdf")
            pdf_path.write_bytes(b"%PDF-1.4 fake pdf content")
            result.report_path = pdf_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(out_dir)

        # PDF should be promoted to root
        assert (out_dir / "report.pdf").exists()
        assert result.report_path == out_dir / "report.pdf"

        # Markdown source should also be preserved alongside PDF
        assert (out_dir / "report.md").exists()
        assert result.report_md_path == out_dir / "report.md"

        # No report/ subdirectory
        assert not (out_dir / "report").exists()

    def test_no_report_no_build_dir(self, tmp_path, monkeypatch):
        """With include_report=False, no report.pdf or .build/ directory is created."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=True,
            keep_build_artifacts=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(out_dir)

        assert result.success
        assert result.report_path is None
        assert not (out_dir / "report.pdf").exists()
        assert not (out_dir / "report.md").exists()
        assert not (out_dir / ".build").exists()

    def test_keep_versions_bypasses_artifact_cleanup(self, tmp_path, monkeypatch):
        """With latest_report_only=False, no .build/ directory is created."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        out_dir.mkdir(parents=True, exist_ok=True)

        def fake_generate_report(self_pkg, od, result):
            report_path = self._fake_report_generate(od, 1)
            result.report_path = report_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=False,
            latest_report_only=False,
            keep_build_artifacts=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        pkg.export(out_dir)

        # vN/ directories preserved
        assert (out_dir / "v1").exists()
        # No .build/ directory (flattening was skipped)
        assert not (out_dir / ".build").exists()
        # No report at root (stays in vN/)
        assert not (out_dir / "report.md").exists()

    def test_manifest_checksums_report_at_root(self, tmp_path, monkeypatch):
        """Manifest should checksum report.md at root, not report/report.md."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        out_dir.mkdir(parents=True, exist_ok=True)

        def fake_generate_report(self_pkg, od, result):
            report_path = self._fake_report_generate(od, 1)
            result.report_path = report_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=True,
            latest_report_only=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        pkg.export(out_dir)

        # Parse manifest
        import json

        manifest = json.loads((out_dir / "manifest.json").read_text())

        # Manifest should have "report.md" key (at root), not "report/report.md"
        assert "report.md" in manifest["files"]
        assert "report/report.md" not in manifest.get("files", {})

    def test_manifest_includes_both_pdf_and_md(self, tmp_path, monkeypatch):
        """Manifest should include checksums for both report.pdf and report.md."""
        pcb = self._setup_project(tmp_path)
        out_dir = tmp_path / "output"

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        out_dir.mkdir(parents=True, exist_ok=True)

        def fake_generate_report(self_pkg, od, result):
            # Create both MD and PDF in v1/
            report_path = self._fake_report_generate(od, 1)
            pdf_path = report_path.with_suffix(".pdf")
            pdf_path.write_bytes(b"%PDF-1.4 fake pdf content")
            result.report_path = pdf_path

        monkeypatch.setattr(ManufacturingPackage, "_generate_report", fake_generate_report)

        config = ManufacturingConfig(
            include_report=True,
            include_project_zip=False,
            include_manifest=True,
            latest_report_only=True,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(out_dir)

        # Both files should exist at root
        assert (out_dir / "report.pdf").exists()
        assert (out_dir / "report.md").exists()

        # result should track both paths
        assert result.report_path == out_dir / "report.pdf"
        assert result.report_md_path == out_dir / "report.md"

        # Both should appear in all_files
        all_file_names = [f.name for f in result.all_files]
        assert "report.pdf" in all_file_names
        assert "report.md" in all_file_names

        # Parse manifest -- both should have checksums
        import json

        manifest = json.loads((out_dir / "manifest.json").read_text())
        assert "report.pdf" in manifest["files"]
        assert "report.md" in manifest["files"]

    def test_cli_keep_build_artifacts_flag(self):
        """CLI --keep-build-artifacts flag parses correctly."""
        import argparse

        # We just need to verify the argument parses without running the export
        parser = argparse.ArgumentParser()
        parser.add_argument("--keep-build-artifacts", action="store_true")
        args = parser.parse_args(["--keep-build-artifacts"])
        assert args.keep_build_artifacts is True

        args_default = parser.parse_args([])
        assert args_default.keep_build_artifacts is False


class TestGerberCleanup:
    """Tests for gerber file cleanup after zip creation."""

    def test_clean_after_zip_default(self):
        """clean_after_zip defaults to True."""
        from kicad_tools.export.gerber import GerberConfig

        config = GerberConfig()
        assert config.clean_after_zip is True

    def test_clean_after_zip_removes_files(self, tmp_path):
        """After creating zip, individual gerber files should be removed."""
        from kicad_tools.export.gerber import GerberExporter

        gerber_dir = tmp_path / "gerbers"
        gerber_dir.mkdir()

        # Create some fake gerber files
        (gerber_dir / "F_Cu.gtl").write_text("gerber data")
        (gerber_dir / "B_Cu.gbl").write_text("gerber data")
        (gerber_dir / "board.drl").write_text("drill data")

        # Create a zip manually
        zip_path = gerber_dir / "gerbers.zip"
        import zipfile

        with zipfile.ZipFile(zip_path, "w") as zf:
            for f in gerber_dir.iterdir():
                if f.is_file() and f != zip_path:
                    zf.write(f, f.name)

        # Run cleanup
        GerberExporter._clean_after_zip(gerber_dir, zip_path)

        # Only the zip should remain
        remaining = list(gerber_dir.iterdir())
        assert len(remaining) == 1
        assert remaining[0] == zip_path

    def test_keep_gerber_files(self):
        """clean_after_zip=False preserves individual files."""
        from kicad_tools.export.gerber import GerberConfig

        config = GerberConfig(clean_after_zip=False)
        assert config.clean_after_zip is False


class TestReadmeGeneration:
    """Tests for README.txt generation in manufacturing packages."""

    @pytest.mark.parametrize(
        ("manufacturer", "has_cpl", "expect_preview"),
        [
            ("jlcpcb", True, True),
            ("jlcpcb-tier1", True, True),
            ("jlcpcb", False, False),
            ("pcbway", True, False),
        ],
    )
    def test_jlcpcb_cpl_preview(self, tmp_path, manufacturer, has_cpl, expect_preview):
        from kicad_tools.export.assembly import AssemblyPackageResult

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        package = ManufacturingPackage(pcb_path=pcb, manufacturer=manufacturer)
        result = ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(
                output_dir=tmp_path,
                pnp_path=tmp_path / "cpl.csv" if has_cpl else None,
            ),
        )

        package._generate_readme(tmp_path, result)

        readme = result.readme_path.read_text()
        assert ("JLCPCB placement preview" in readme) is expect_preview
        if expect_preview:
            assert "footprint table" in readme
            assert "pin 1" in readme

    def test_readme_generated_by_default(self, tmp_path, monkeypatch):
        """README.txt should be generated by default."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator\n")
            return assembly.AssemblyPackageResult(
                output_dir=od,
                bom_path=bom_path,
            )

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "output")

        assert result.readme_path is not None
        assert result.readme_path.exists()
        assert result.readme_path.name == "README.txt"

        content = result.readme_path.read_text()
        assert "Manufacturing Package" in content
        assert "jlcpcb" in content
        assert "bom_jlcpcb.csv" in content

    def test_include_readme_false(self):
        """include_readme=False should skip README generation."""
        config = ManufacturingConfig(include_readme=False)
        assert config.include_readme is False

    def test_config_default_include_readme(self):
        """include_readme defaults to True."""
        config = ManufacturingConfig()
        assert config.include_readme is True

    def test_positional_rule_opt_out_preserves_source_files(self, local_symbol_project, tmp_path):
        pcb = local_symbol_project
        dru = pcb.with_suffix(".kicad_dru")
        dru.write_bytes(b"(version 1)\n")
        sources = (pcb, pcb.with_suffix(".kicad_pro"), dru)
        before = {path: path.read_bytes() for path in sources}
        options = ManufacturingConfig(
            include_bom=False,
            include_pnp=False,
            include_gerbers=False,
            include_report=False,
            include_project_zip=False,
            auto_lcsc=False,
            preflight=PreflightConfig(skip_all=True),
        )
        # Before readme_text was added, the 35th positional argument disabled rule emission.
        positional = [
            name
            for name, parameter in signature(ManufacturingConfig).parameters.items()
            if parameter.kind is Parameter.POSITIONAL_OR_KEYWORD
        ]
        assert positional[34] == "emit_drc_constraints"
        prefix = [getattr(options, name) for name in positional[:34]]
        config = ManufacturingConfig(*prefix, False, silk_fix=False)
        assert config.emit_drc_constraints is False
        package = ManufacturingPackage(pcb, manufacturer="jlcpcb-tier1", config=config)
        result = package.export(tmp_path / "output")

        assert result.success, result.errors
        assert verify_manifest(result.manifest_path) == []
        assert result.readme_path.read_bytes().startswith(b"Manufacturing Package for ")
        assert {path: path.read_bytes() for path in sources} == before

    def test_readme_text_ships_as_the_bytes_the_manifest_verified(self, tmp_path, monkeypatch):
        """A curated README is hashed by the manifest, not written over it (Issue #10755).

        A recipe that overwrote ``README.txt`` after ``export`` left the manifest
        describing the generic README the exporter had just hashed, so
        ``verify_manifest`` failed on every fresh export.
        """
        import hashlib

        from kicad_tools.export import assembly

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom_path)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        text = "Order the PAID 0.15 mm minimum MECHANICAL via-hole option.\n"
        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_all=True),
            readme_text=text,
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "output")

        assert result.success, result.errors
        assert result.readme_path is not None
        assert result.readme_path.read_bytes() == text.encode("utf-8")
        assert verify_manifest(result.manifest_path) == []
        entry = json.loads(result.manifest_path.read_text())["files"]["README.txt"]
        assert entry == {
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "size": len(text.encode("utf-8")),
        }

    def test_readme_text_obeys_include_readme_false(self, tmp_path, monkeypatch):
        """include_readme=False writes no README even when readme_text is set."""
        from kicad_tools.export import assembly

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom_path)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            include_readme=False,
            preflight=PreflightConfig(skip_all=True),
            readme_text="not written",
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "output")

        assert result.success, result.errors
        assert result.readme_path is None
        assert not (tmp_path / "output" / "README.txt").exists()
        assert "README.txt" not in json.loads(result.manifest_path.read_text())["files"]


class TestTHTHandSolderDocumentation:
    """README/report documentation of the CPL's hand-solder THT set (issue #3539)."""

    @staticmethod
    def _tht_placements(refs_values_footprints):
        from kicad_tools.export.pnp import PlacementData

        return [
            PlacementData(ref, value, footprint, 0.0, 0.0, 0.0, "F.Cu")
            for ref, value, footprint in refs_values_footprints
        ]

    def _export(self, tmp_path, monkeypatch, tht_excluded):
        """Run a ManufacturingPackage export with a faked assembly stage."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator\n")
            pnp_path = od / "cpl_jlcpcb.csv"
            pnp_path.write_text("Designator,Val\n")
            return assembly.AssemblyPackageResult(
                output_dir=od,
                bom_path=bom_path,
                pnp_path=pnp_path,
                tht_excluded=tht_excluded,
            )

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        return pkg.export(tmp_path / "output")

    def test_readme_lists_hand_solder_refs(self, tmp_path, monkeypatch):
        """README.txt's CPL entry must enumerate the excluded THT refs."""
        tht = self._tht_placements(
            [
                ("J1", "Conn_01x04", "PinHeader_1x04"),
                ("R6", "1k", "R_Axial"),
                ("SW1", "SW_Push", "SW_PUSH_6mm"),
            ]
        )
        result = self._export(tmp_path, monkeypatch, tht)

        assert result.readme_path is not None
        content = result.readme_path.read_text()
        assert "cpl_jlcpcb.csv" in content
        assert "3 through-hole component(s)" in content
        assert "hand-soldered" in content
        assert "J1, R6, SW1" in content

    def test_readme_no_note_for_smd_only_board(self, tmp_path, monkeypatch):
        """SMD-only boards must not get a spurious hand-solder note."""
        result = self._export(tmp_path, monkeypatch, [])

        content = result.readme_path.read_text()
        assert "cpl_jlcpcb.csv" in content
        assert "hand-soldered" not in content
        assert "through-hole" not in content

    def test_tht_component_groups_from_assembly_result(self, tmp_path):
        """_tht_component_groups produces BOM-style rows for the report."""
        from kicad_tools.export.assembly import AssemblyPackageResult

        result = ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(
                output_dir=tmp_path,
                tht_excluded=self._tht_placements(
                    [
                        ("R20", "1k", "R_Axial"),
                        ("R6", "1k", "R_Axial"),
                        ("J1", "Conn_01x04", "PinHeader_1x04"),
                    ]
                ),
            ),
        )

        rows = ManufacturingPackage._tht_component_groups(result)
        assert rows == [
            {"value": "Conn_01x04", "footprint": "PinHeader_1x04", "qty": 1, "refs": "J1"},
            {"value": "1k", "footprint": "R_Axial", "qty": 2, "refs": "R6, R20"},
        ]

    def test_tht_component_groups_empty_cases(self, tmp_path):
        """No assembly result or empty exclusion set -> no rows."""
        from kicad_tools.export.assembly import AssemblyPackageResult

        no_assembly = ManufacturingResult(output_dir=tmp_path)
        assert ManufacturingPackage._tht_component_groups(no_assembly) == []

        empty = ManufacturingResult(
            output_dir=tmp_path,
            assembly_result=AssemblyPackageResult(output_dir=tmp_path),
        )
        assert ManufacturingPackage._tht_component_groups(empty) == []


class TestDRCSafetyFloor:
    """Tests for the connectivity safety floor (#3912).

    Shipping a shorted board is never safe, so a pre-existing DRC report
    containing SHORTING_ITEMS (or other connectivity errors) must block
    export even when preflight is fully skipped (``skip_all=True``).
    """

    @staticmethod
    def _write_shorting_drc_report(path: Path) -> None:
        """Write a kct-check-format DRC report with one net short."""
        report = {
            "file": "board.kicad_pcb",
            "manufacturer": "jlcpcb",
            "summary": {"errors": 1, "warnings": 0, "passed": False},
            "violations": [
                {
                    "rule_id": "shorting_items",
                    "severity": "error",
                    "message": "Two items share a net (net GND / net PHASE_A)",
                    "items": ["Track [GND]", "Track [PHASE_A]"],
                }
            ],
        }
        path.write_text(json.dumps(report))

    @staticmethod
    def _write_clean_drc_report(path: Path) -> None:
        """Write a kct-check-format DRC report with no errors."""
        report = {
            "file": "board.kicad_pcb",
            "manufacturer": "jlcpcb",
            "summary": {"errors": 0, "warnings": 0, "passed": True},
            "violations": [],
        }
        path.write_text(json.dumps(report))

    def _patch_assembly(self, monkeypatch):
        from kicad_tools.export import assembly

        called = {"value": False}

        def fake_assembly_export(self, output_dir=None):
            called["value"] = True
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom_path)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)
        return called

    def test_skip_preflight_does_not_suppress_shorts(self, tmp_path, monkeypatch):
        """skip_all=True must NOT suppress the safety floor on net shorts."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        # Pre-existing DRC report next to the PCB, containing a short.
        self._write_shorting_drc_report(project_dir / "drc_report.json")

        assembly_called = self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "out")

        # Export must fail and must not have written any assembly artifacts.
        assert not result.success, "Safety floor should block export on shorts"
        assert any("short" in e.lower() for e in result.errors), result.errors
        assert not assembly_called["value"], "Assembly must not run when floor blocks"

    def test_safety_floor_reads_explicit_report_path(self, tmp_path, monkeypatch):
        """An explicit drc_report_path with shorts also blocks export."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        report_path = tmp_path / "custom_drc.json"
        self._write_shorting_drc_report(report_path)

        self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            preflight=PreflightConfig(skip_all=True, drc_report_path=str(report_path)),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "out")

        assert not result.success
        assert any("short" in e.lower() for e in result.errors), result.errors

    def test_safety_floor_warns_on_empty_report(self, tmp_path, monkeypatch, caplog):
        """A zero-byte report (killed kicad-cli) warns instead of reading as clean (#6742)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        (project_dir / "drc_report.json").write_text("")

        self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        with caplog.at_level(logging.WARNING):
            pkg.export(tmp_path / "out")

        assert any(
            "is empty" in r.getMessage() and "killed" in r.getMessage() for r in caplog.records
        )

    def test_skip_drc_floor_overrides_safety_floor(self, tmp_path, monkeypatch, caplog):
        """The explicit --skip-drc-floor escape hatch bypasses the floor -- loudly."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        self._write_shorting_drc_report(project_dir / "drc_report.json")

        assembly_called = self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            include_readme=False,
            preflight=PreflightConfig(skip_all=True, skip_drc_floor=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        with caplog.at_level(logging.WARNING, logger="kicad_tools.export.manufacturing"):
            result = pkg.export(tmp_path / "out")

        # With the escape hatch, the floor does not fire and assembly runs.
        assert assembly_called["value"], "Assembly should run when floor is skipped"
        assert result.success, f"Unexpected errors: {result.errors}"

        # Bypassing the floor must leave a loud audit trail: both a logged
        # warning and a result.warnings entry (surfaced in export output).
        assert any(
            "--skip-drc-floor" in rec.getMessage() and rec.levelno == logging.WARNING
            for rec in caplog.records
        ), "Expected a logger.warning when the floor is bypassed"
        assert any("--skip-drc-floor" in w for w in result.warnings), (
            f"Expected a result.warnings entry; got {result.warnings}"
        )

    def test_stale_drc_report_emits_warning(self, tmp_path, monkeypatch, caplog):
        """A DRC report bound to other PCB content emits a stale warning.

        Issue #7190: staleness is judged by the report's recorded
        ``pcb_sha256`` (mtimes are meaningless after a git checkout), not by
        mtime.  The floor still blocks on the stale FAIL (staleness in the
        blocking direction is the safe side); the warning just explains it.
        """
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        report = project_dir / "drc_report.json"
        self._write_shorting_drc_report(report)
        data = json.loads(report.read_text())
        data["pcb_sha256"] = "0" * 64  # generated for some older PCB bytes
        report.write_text(json.dumps(data))

        self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            include_readme=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        with caplog.at_level(logging.WARNING, logger="kicad_tools.export.manufacturing"):
            result = pkg.export(tmp_path / "out")

        # Still blocks (stale FAIL is the safe side).
        assert not result.success
        # And warns that the verdict may be stale.
        assert any(
            "not bound to the PCB's current content (mismatch)" in rec.getMessage()
            for rec in caplog.records
        ), "Expected a stale-binding warning when the report hashes other PCB bytes"

    def test_bound_drc_report_emits_no_stale_warning(self, tmp_path, monkeypatch, caplog):
        """A report whose pcb_sha256 matches the PCB is not called stale,
        whatever the files' mtimes (issue #7190)."""
        import hashlib
        import os

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        report = project_dir / "drc_report.json"
        self._write_clean_drc_report(report)
        data = json.loads(report.read_text())
        data["pcb_sha256"] = hashlib.sha256(pcb.read_bytes()).hexdigest()
        report.write_text(json.dumps(data))
        pcb_mtime = pcb.stat().st_mtime
        os.utime(report, (pcb_mtime - 100, pcb_mtime - 100))

        self._patch_assembly(monkeypatch)
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            include_readme=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        with caplog.at_level(logging.WARNING, logger="kicad_tools.export.manufacturing"):
            result = pkg.export(tmp_path / "out")

        assert result.success, result.errors
        assert not any("not bound" in rec.getMessage() for rec in caplog.records)

    def test_clean_drc_report_does_not_block(self, tmp_path, monkeypatch):
        """A clean pre-existing DRC report must not block export (no regression)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        self._write_clean_drc_report(project_dir / "drc_report.json")

        assembly_called = self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            include_readme=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "out")

        assert assembly_called["value"]
        assert result.success, f"Unexpected errors: {result.errors}"

    def test_no_drc_report_does_not_block(self, tmp_path, monkeypatch):
        """With no DRC report on disk, the floor is a no-op (no false-positive)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        # No drc_report.json written.

        assembly_called = self._patch_assembly(monkeypatch)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            include_readme=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        result = pkg.export(tmp_path / "out")

        assert assembly_called["value"]
        assert result.success, f"Unexpected errors: {result.errors}"


class TestDRCSafetyFloorOpensAndSource:
    """Issue #7091: the floor reads opens and ignores another board's report.

    Since #4498 KiCad's ``unconnected_items`` live outside
    ``DRCReport.errors``; the floor must read them through
    ``connectivity_items()``.  A report generated for a different PCB is not
    evidence for this board, so it is treated like a missing report.
    """

    @staticmethod
    def _write_kicad_cli_report(path: Path, source: str, open_severity: str | None = "error"):
        unconnected = []
        if open_severity is not None:
            unconnected = [
                {
                    "type": "unconnected_items",
                    "severity": open_severity,
                    "description": "Missing connection between items",
                    "items": [
                        {"description": "Pad 1 [VCC] of C1", "pos": {"x": 1.0, "y": 1.0}},
                        {"description": "Pad 1 [VCC] of C2", "pos": {"x": 2.0, "y": 1.0}},
                    ],
                }
            ] * 36
        path.write_text(
            json.dumps(
                {
                    "$schema": "https://schemas.kicad.org/drc.v1.json",
                    "source": source,
                    "kicad_version": "10.0.6",
                    "coordinate_units": "mm",
                    "violations": [],
                    "unconnected_items": unconnected,
                    "schematic_parity": [],
                }
            )
        )

    def _export(
        self, tmp_path, monkeypatch, pcb_name="board.kicad_pcb", strict=False, skip_all=True, **pf
    ):
        project_dir = tmp_path / "project"
        project_dir.mkdir(exist_ok=True)
        pcb = project_dir / pcb_name
        pcb.write_text("(kicad_pcb)")
        pcb.with_suffix(".kicad_sch").write_text("(kicad_sch)")
        assembly_called = TestDRCSafetyFloor._patch_assembly(self, monkeypatch)
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            include_manifest=False,
            include_readme=False,
            strict_preflight=strict,
            preflight=PreflightConfig(skip_all=skip_all, **pf),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        return pkg.export(tmp_path / "out"), assembly_called

    def test_unconnected_items_block_export(self, tmp_path, monkeypatch):
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(tmp_path / "project" / "drc_report.json", "board.kicad_pcb")
        result, assembly_called = self._export(tmp_path, monkeypatch)
        assert not result.success
        assert not assembly_called["value"], "Nothing may be written when the floor blocks"
        msg = " ".join(result.errors)
        assert "36 connectivity error(s) (0 net short(s), 36 unconnected item(s))" in msg
        assert "shorts/opens" in msg

    def test_warning_severity_opens_do_not_block(self, tmp_path, monkeypatch):
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(
            tmp_path / "project" / "drc_report.json", "board.kicad_pcb", open_severity="warning"
        )
        result, assembly_called = self._export(tmp_path, monkeypatch)
        assert result.success, result.errors
        assert assembly_called["value"]

    def test_waived_opens_do_not_block(self, tmp_path, monkeypatch):
        from kicad_tools.drc.report import DRCReport

        (tmp_path / "project").mkdir()
        report_path = tmp_path / "project" / "drc_report.json"
        self._write_kicad_cli_report(report_path, "board.kicad_pcb")
        real_load = DRCReport.load

        def load_waived(path):
            report = real_load(path)
            for v in report.unconnected_items:
                v.waived = True
            return report

        monkeypatch.setattr(DRCReport, "load", staticmethod(load_waived))
        result, _ = self._export(tmp_path, monkeypatch)
        assert result.success, result.errors

    def test_skip_drc_floor_bypasses_opens(self, tmp_path, monkeypatch):
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(tmp_path / "project" / "drc_report.json", "board.kicad_pcb")
        result, assembly_called = self._export(tmp_path, monkeypatch, skip_drc_floor=True)
        assert result.success, result.errors
        assert assembly_called["value"]

    def test_report_for_other_board_is_not_evidence(self, tmp_path, monkeypatch, caplog):
        """The ``*_routed`` sibling's report: warning only, never a block or a pass."""
        (tmp_path / "project").mkdir()
        # Even a FAILing report for another board must not block this one
        # (it says nothing about this board): same policy as a missing report.
        self._write_kicad_cli_report(
            tmp_path / "project" / "drc_report.json", "/abs/elsewhere/x_routed.kicad_pcb"
        )
        with caplog.at_level(logging.WARNING, logger="kicad_tools.export.manufacturing"):
            result, assembly_called = self._export(tmp_path, monkeypatch, pcb_name="x.kicad_pcb")
        assert result.success, result.errors
        assert assembly_called["value"]
        assert any("is for x_routed.kicad_pcb, not x.kicad_pcb" in w for w in result.warnings), (
            result.warnings
        )
        assert any("x_routed.kicad_pcb" in r.getMessage() for r in caplog.records)

    def test_strict_blocks_auto_discovered_other_board_report(self, tmp_path, monkeypatch):
        """--strict-preflight: a sibling report for another board blocks, nothing written."""
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(
            tmp_path / "project" / "drc_report.json", "/abs/elsewhere/x_routed.kicad_pcb"
        )
        result, assembly_called = self._export(
            tmp_path, monkeypatch, pcb_name="x.kicad_pcb", strict=True
        )
        assert not result.success
        assert not assembly_called["value"]
        assert not (tmp_path / "out").exists()
        assert any("is for x_routed.kicad_pcb" in e for e in result.errors), result.errors

    def test_strict_preflight_drc_check_fails_on_other_board_report(self, tmp_path, monkeypatch):
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(
            tmp_path / "project" / "drc_report.json", "/abs/elsewhere/x_routed.kicad_pcb"
        )
        result, assembly_called = self._export(
            tmp_path,
            monkeypatch,
            pcb_name="x.kicad_pcb",
            strict=True,
            skip_all=False,
            skip_drc_floor=True,
        )
        assert not result.success
        assert not assembly_called["value"]
        assert not (tmp_path / "out").exists()
        assert any("Preflight FAIL [drc]" in e for e in result.errors), result.errors

    def test_non_strict_other_board_report_warns_and_exports(self, tmp_path, monkeypatch):
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(
            tmp_path / "project" / "drc_report.json", "/abs/elsewhere/x_routed.kicad_pcb"
        )
        result, assembly_called = self._export(
            tmp_path, monkeypatch, pcb_name="x.kicad_pcb", strict=False
        )
        assert result.success, result.errors
        assert assembly_called["value"]
        assert any("is for x_routed.kicad_pcb" in w for w in result.warnings)

    def test_explicit_report_for_other_board_is_not_evidence(self, tmp_path, monkeypatch):
        report_path = tmp_path / "custom.json"
        self._write_kicad_cli_report(report_path, "other.kicad_pcb")
        result, _ = self._export(tmp_path, monkeypatch, drc_report_path=str(report_path))
        assert result.success, result.errors
        assert any("is for other.kicad_pcb" in w for w in result.warnings)

    def test_report_without_source_still_blocks(self, tmp_path, monkeypatch):
        (tmp_path / "project").mkdir()
        self._write_kicad_cli_report(tmp_path / "project" / "drc_report.json", "")
        result, _ = self._export(tmp_path, monkeypatch)
        assert not result.success


class TestManufacturingPreflightSpecOverlay:
    """Integration: preflight run by ManufacturingPackage must not falsely
    warn about LCSC fields that the ``.kct`` spec overlay will populate
    (issue #3926).

    Preflight (Step 0) sees a raw BOM; the spec overlay is applied later in
    the assembly pipeline (Step 1).  The manufacturing package must wire the
    checker to the board directory so ``find_spec_file`` locates the spec and
    the ``bom_fields`` check can distinguish spec-covered from truly-missing
    LCSC.
    """

    def _make_bom_all_missing_lcsc(self, refs):
        """Build a raw BOM (no LCSC set) for the given references."""
        from kicad_tools.schema.bom import BOM, BOMItem

        return BOM(
            items=[
                BOMItem(reference=r, value="100nF", footprint="C_0402", lib_id="Device:C", lcsc="")
                for r in refs
            ]
        )

    def _write_project(self, tmp_path, kct_body=None):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        if kct_body is not None:
            (project_dir / "project.kct").write_text(kct_body)
        return project_dir, pcb

    def _bom_fields_result(self, pkg, monkeypatch, bom):
        """Run only ``_check_bom_fields`` on a checker wired like the package.

        The checker is constructed with the same paths the manufacturing
        package would use (``pkg.pcb_path`` lives in the board directory), so
        ``find_spec_file`` locates the sibling ``project.kct`` exactly as it
        does in the real Step-0 preflight.  We mock only ``_load_bom`` to
        supply a raw (pre-overlay) BOM without needing a parseable PCB.
        """
        checker = PreflightChecker(
            pcb_path=pkg.pcb_path,
            schematic_path=pkg.schematic_path,
            manufacturer=pkg.manufacturer,
            config=PreflightConfig(),
            bom_source=pkg.config.bom_source,
        )
        monkeypatch.setattr(checker, "_load_bom", lambda: bom)
        return checker._check_bom_fields()

    def test_spec_covered_lcsc_no_false_warn(self, tmp_path, monkeypatch):
        """Board with a spec covering all items => no bom_fields LCSC WARN."""
        kct = (
            'kct_version: "1.0"\n'
            "project:\n"
            '  name: "T"\n'
            '  revision: "A"\n'
            "bom_entries:\n"
            "  - ref: C1\n"
            "    part: MPN1\n"
            "    lcsc: C111\n"
            "  - ref: C2\n"
            "    part: MPN2\n"
            "    lcsc: C222\n"
        )
        _, pcb = self._write_project(tmp_path, kct)
        config = ManufacturingConfig(include_report=False)
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)

        bom = self._make_bom_all_missing_lcsc(["C1", "C2"])
        result = self._bom_fields_result(pkg, monkeypatch, bom)

        assert result.status == "OK"
        assert "missing LCSC" not in result.message
        assert "missing LCSC" not in result.details

    def test_no_spec_still_warns(self, tmp_path, monkeypatch):
        """Board with no spec file => genuine missing-LCSC WARN still fires."""
        _, pcb = self._write_project(tmp_path, kct_body=None)
        config = ManufacturingConfig(include_report=False)
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)

        bom = self._make_bom_all_missing_lcsc(["C1", "C2"])
        result = self._bom_fields_result(pkg, monkeypatch, bom)

        assert result.status == "WARN"
        assert "2/2 active item(s) missing LCSC part number" in result.details


class TestPreflightLCSCReconciliation:
    """``bom_fields`` must reflect post-``--auto-lcsc`` state (issue #4591).

    Preflight (Step 0) runs before any file is written -- deliberately, so
    ``--strict-preflight`` can abort with nothing on disk.  It therefore
    cannot know what ``enrich_bom_lcsc`` (Step 1) will resolve, since that
    needs parts-API / cache I/O.  ``_reconcile_preflight_lcsc`` updates the
    recorded result after enrichment and before the manifest is serialized.
    """

    def _write_project(self, tmp_path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        return pcb

    def _enrichment(self, *, auto=0, unmatched_refs=(), spec_unresolved_refs=()):
        from kicad_tools.export.bom_enrich import EnrichmentEntry, EnrichmentReport

        entries = [
            EnrichmentEntry(
                value="100nF",
                footprint="C_0402",
                references=[f"C{i}"],
                lcsc_part=f"C{1000 + i}",
                source="auto",
            )
            for i in range(auto)
        ]
        entries += [
            EnrichmentEntry(
                value="X",
                footprint="F",
                references=[ref],
                lcsc_part="",
                source="unmatched",
            )
            for ref in unmatched_refs
        ]
        entries += [
            EnrichmentEntry(
                value="Samtec TSW-102-07-G-S",
                footprint="Connector:TSW",
                references=[ref],
                lcsc_part="",
                source="spec_unresolved",
                error="explicit MPN set via project spec/CSV with no LCSC",
            )
            for ref in spec_unresolved_refs
        ]
        return EnrichmentReport(entries=entries)

    def _run_export(self, tmp_path, monkeypatch, preflight_results, enrichment):
        """Run a full export with assembly mocked to report ``enrichment``."""
        pcb = self._write_project(tmp_path)

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            res = assembly.AssemblyPackageResult(output_dir=od)
            res.lcsc_enrichment = enrichment
            return res

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)
        monkeypatch.setattr(PreflightChecker, "run_all", lambda self: preflight_results)

        config = ManufacturingConfig(include_report=False, include_project_zip=False)
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        out_dir = tmp_path / "out"
        result = pkg.export(out_dir)
        manifest = json.loads((out_dir / "manifest.json").read_text())
        entry = next(e for e in manifest["preflight"] if e["name"] == "bom_fields")
        return result, entry

    def test_fully_enriched_warn_becomes_ok(self, tmp_path, monkeypatch):
        """Enrichment resolved everything => manifest records OK, not the WARN."""
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="WARN",
                message="BOM field issues: 1 problem(s)",
                details="88/88 active item(s) missing LCSC part number",
            )
        ]
        _, entry = self._run_export(tmp_path, monkeypatch, preflight, self._enrichment(auto=88))
        assert entry["status"] == "OK"
        assert "missing LCSC part number" not in entry["message"]
        assert "missing LCSC part number" not in entry.get("details", "")
        assert "88 group(s) received LCSC from enrichment" in entry["details"]

    def test_partial_enrichment_names_only_unmatched(self, tmp_path, monkeypatch):
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="WARN",
                message="BOM field issues: 1 problem(s)",
                details="10/10 active item(s) missing LCSC part number",
            )
        ]
        _, entry = self._run_export(
            tmp_path,
            monkeypatch,
            preflight,
            self._enrichment(auto=8, unmatched_refs=("U7", "U9")),
        )
        assert entry["status"] == "WARN"
        assert "2 component group(s) still missing LCSC" in entry["details"]
        assert "U7" in entry["details"]
        assert "U9" in entry["details"]
        assert "10/10" not in entry["details"]

    def test_spec_unresolved_names_explicitly_sourced_parts(self, tmp_path, monkeypatch):
        """Issue #4995: explicit MPN/supplier (no LCSC) items must surface as
        WARN with a distinct 'explicitly sourced' clause -- not a silent OK,
        and not the generic 'no match found' wording used for real misses.
        """
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="WARN",
                message="BOM field issues: 1 problem(s)",
                details="3/3 active item(s) missing LCSC part number",
            )
        ]
        _, entry = self._run_export(
            tmp_path,
            monkeypatch,
            preflight,
            self._enrichment(auto=2, spec_unresolved_refs=("J1",)),
        )
        assert entry["status"] == "WARN"
        assert "explicitly sourced outside LCSC" in entry["details"]
        assert "J1" in entry["details"]
        # Must not be conflated with the generic "still missing LCSC"
        # (no-match) wording, which is reserved for entries actually sent
        # through -- and rejected by -- the auto-matcher.
        assert "still missing LCSC part number after enrichment" not in entry["details"]

    def test_fail_is_never_downgraded(self, tmp_path, monkeypatch):
        """A FAIL (missing footprint) survives reconciliation verbatim."""
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="FAIL",
                message="BOM field issues: 2 problem(s)",
                details=(
                    "1 item(s) missing footprint: U1; 5/5 active item(s) missing LCSC part number"
                ),
            )
        ]
        _, entry = self._run_export(tmp_path, monkeypatch, preflight, self._enrichment(auto=5))
        assert entry["status"] == "FAIL"
        assert entry["details"] == (
            "1 item(s) missing footprint: U1; 5/5 active item(s) missing LCSC part number"
        )

    def test_non_lcsc_warn_clause_is_preserved(self, tmp_path, monkeypatch):
        """A missing-value WARN keeps the entry at WARN after LCSC resolves."""
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="WARN",
                message="BOM field issues: 2 problem(s)",
                details=(
                    "1 item(s) missing value: R9; 4/4 active item(s) missing LCSC part number"
                ),
            )
        ]
        _, entry = self._run_export(tmp_path, monkeypatch, preflight, self._enrichment(auto=4))
        assert entry["status"] == "WARN"
        assert "1 item(s) missing value: R9" in entry["details"]
        assert "missing LCSC part number" not in entry["details"]

    def test_no_enrichment_report_is_noop(self, tmp_path, monkeypatch):
        """``--no-auto-lcsc`` (no report) must leave the entry untouched."""
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="WARN",
                message="BOM field issues: 1 problem(s)",
                details="3/3 active item(s) missing LCSC part number",
            )
        ]
        _, entry = self._run_export(tmp_path, monkeypatch, preflight, None)
        assert entry["status"] == "WARN"
        assert entry["details"] == "3/3 active item(s) missing LCSC part number"

    def test_ok_entry_without_lcsc_clause_untouched(self, tmp_path, monkeypatch):
        """The #3926 spec-overlay note must not be rewritten."""
        preflight = [
            PreflightResult(
                name="bom_fields",
                status="OK",
                message="All 4 BOM items have required fields",
                details="4 active item(s) will receive LCSC from spec overlay",
            )
        ]
        _, entry = self._run_export(tmp_path, monkeypatch, preflight, self._enrichment(auto=0))
        assert entry["status"] == "OK"
        assert entry["message"] == "All 4 BOM items have required fields"
        assert entry["details"] == "4 active item(s) will receive LCSC from spec overlay"

    def test_skip_preflight_reconciliation_noop(self, tmp_path, monkeypatch):
        """No preflight results => reconciliation is a no-op, not a crash."""
        pcb = self._write_project(tmp_path)

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            res = assembly.AssemblyPackageResult(output_dir=od)
            res.lcsc_enrichment = self_enrichment
            return res

        self_enrichment = self._enrichment(auto=2)
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=False,
            preflight=PreflightConfig(skip_all=True),
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        out_dir = tmp_path / "out"
        result = pkg.export(out_dir)

        assert result.preflight_results == []
        manifest = json.loads((out_dir / "manifest.json").read_text())
        assert "preflight" not in manifest


# ---------------------------------------------------------------------------
# Issue #10431: supplementary purchasing list
# ---------------------------------------------------------------------------

# The fuse section of a two-layer bench controller: three placed holders (one
# merged JLCPCB row) and a wire-land footprint. Every identifier is synthetic.
FUSE_BOM = (
    b"\xef\xbb\xbfComment,Designator,Footprint,LCSC Part #\r\n"
    b'SYN-HOLDER-5X20,"F1,F2,F3",Fuseholder:Fuseholder_5x20_SMD,C7000001\r\n'
    b"Wire land,J2,Connector:WireLand_2pin,C7000002\r\n"
)
FUSE_CPL = (
    b"\xef\xbb\xbfDesignator,Val,Package,Mid X,Mid Y,Rotation,Layer\r\n"
    b"F1,SYN-HOLDER-5X20,Fuseholder_5x20_SMD,10mm,20mm,0,Top\r\n"
    b"F2,SYN-HOLDER-5X20,Fuseholder_5x20_SMD,15mm,20mm,0,Top\r\n"
    b"F3,SYN-HOLDER-5X20,Fuseholder_5x20_SMD,20mm,20mm,0,Top\r\n"
    b"J2,Wire land,WireLand_2pin,25mm,20mm,0,Top\r\n"
)
FUSE_PURCHASING = (
    "purchasing:\n"
    "  - description: Snap-on cover for the 5 x 20 mm fuse holder\n"
    "    quantity: 3\n"
    "    refs: [F1, F2, F3]\n"
    "    manufacturer: Example Fuse Co\n"
    "    mpn: SYN-COVER-1\n"
    "  - description: 5 x 20 mm cartridge, AC\n"
    "    quantity: 1\n"
    "    refs: [F1]\n"
    "    manufacturer: Example Fuse Co\n"
    "    mpn: SYN-CART-AC\n"
    "  - description: 5 x 20 mm cartridge, DC\n"
    "    quantity: 2\n"
    "    refs: [F2, F3]\n"
    "    pending: DC rating and breaking capacity still to be chosen\n"
    "  - description: Chassis ballast resistor, wire wound\n"
    "    quantity: 1\n"
    "    refs: [J2]\n"
    "    manufacturer: Example Resistor Co\n"
    "    mpn: SYN-BALLAST-1\n"
    "  - description: Mains cord set\n"
    "    quantity: 1\n"
    "    manufacturer: Example Cable Co\n"
    "    mpn: SYN-CORD-1\n"
)
#: What the export freezes for one board, in the declaration's order.
FUSE_PER_BOARD = {
    "schema_version": 1,
    "items": [
        {
            "description": "Snap-on cover for the 5 x 20 mm fuse holder",
            "per_board": 3,
            "refs": ["F1", "F2", "F3"],
            "status": "selected",
            "manufacturer": "Example Fuse Co",
            "mpn": "SYN-COVER-1",
        },
        {
            "description": "5 x 20 mm cartridge, AC",
            "per_board": 1,
            "refs": ["F1"],
            "status": "selected",
            "manufacturer": "Example Fuse Co",
            "mpn": "SYN-CART-AC",
        },
        {
            "description": "5 x 20 mm cartridge, DC",
            "per_board": 2,
            "refs": ["F2", "F3"],
            "status": "pending",
            "pending": "DC rating and breaking capacity still to be chosen",
        },
        {
            "description": "Chassis ballast resistor, wire wound",
            "per_board": 1,
            "refs": ["J2"],
            "status": "selected",
            "manufacturer": "Example Resistor Co",
            "mpn": "SYN-BALLAST-1",
        },
        {
            "description": "Mains cord set",
            "per_board": 1,
            "refs": [],
            "status": "selected",
            "manufacturer": "Example Cable Co",
            "mpn": "SYN-CORD-1",
        },
    ],
}

SWITCH_LAND = """\
(kicad_pcb
  (version 20241229)
  (generator "kct")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "VDD_CTRL")
  (net 2 "ARMED_3V3")
  (footprint "Connector:WireLand_2pin"
    (layer "F.Cu")
    (uuid "00000000-0000-0000-0000-00000000000a1")
    (at 25 20)
    (property "Reference" "SW1"
      (at 0 -1.5 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-00000000000a2"))
    (property "Value" "Panel switch"
      (at 0 1.5 0) (layer "F.Fab") (uuid "00000000-0000-0000-0000-00000000000a3"))
    (pad "1" thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)
      (layers "*.Cu" "*.Mask") (net 1 "VDD_CTRL"))
    (pad "2" thru_hole oval (at 2.5 0) (size 1.7 1.7) (drill 1)
      (layers "*.Cu" "*.Mask") (net 2 "ARMED_3V3"))
  )
)
"""
SWITCH_ROW = (
    "  - description: Panel toggle switch for the arm position\n"
    "    quantity: 1\n"
    "    refs: [SW1]\n"
    "    manufacturer: Example Switch Co\n"
    "    mpn: SYN-TOGGLE-1\n"
)
SWITCH_MAP = (
    "    terminals:\n"
    "      - terminal: 3\n"
    "        ref: SW1\n"
    "        pad: 1\n"
    "        net: VDD_CTRL\n"
    "      - terminal: 2\n"
    "        ref: SW1\n"
    "        pad: 2\n"
    "        net: ARMED_3V3\n"
    "      - terminal: 1\n"
    "        unused: true\n"
)
SWITCH_ITEM = {
    "description": "Panel toggle switch for the arm position",
    "per_board": 1,
    "refs": ["SW1"],
    "status": "selected",
    "manufacturer": "Example Switch Co",
    "mpn": "SYN-TOGGLE-1",
    "terminals": [
        {"terminal": "3", "ref": "SW1", "pad": "1", "net": "VDD_CTRL"},
        {"terminal": "2", "ref": "SW1", "pad": "2", "net": "ARMED_3V3"},
        {"terminal": "1", "unused": True},
    ],
}
SWITCH_PER_BOARD = {"schema_version": 1, "items": [*FUSE_PER_BOARD["items"], SWITCH_ITEM]}


def _fuse_assembly_export(self, output_dir=None):
    """Stand in for AssemblyPackage.export: the holders and the land are placed."""
    from kicad_tools.export import assembly

    od = Path(output_dir) if output_dir else self.config.output_dir
    od.mkdir(parents=True, exist_ok=True)
    bom_path = od / self.config.bom_filename.format(manufacturer=self.fab_family)
    cpl_path = od / self.config.pnp_filename.format(manufacturer=self.fab_family)
    bom_path.write_bytes(FUSE_BOM)
    cpl_path.write_bytes(FUSE_CPL)
    return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom_path, pnp_path=cpl_path)


class TestPurchasingList:
    """Supplementary procurement rows travel with the bundle (Issue #10431)."""

    @staticmethod
    def _write_spec(pcb, purchasing=""):
        (pcb.parent / "project.kct").write_text(
            "kct_version: '1.0'\nproject:\n  name: Fuse bench controller\n" + purchasing
        )

    @staticmethod
    def _export(monkeypatch, pcb, out_dir, **config):
        from kicad_tools.export import assembly

        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)
        config = ManufacturingConfig(
            include_report=False, preflight=PreflightConfig(skip_all=True), **config
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        return pkg, pkg.export(out_dir)

    @staticmethod
    def _manifest(result):
        return json.loads(result.manifest_path.read_text())["files"]

    @staticmethod
    def _read_exported_list(path):
        from kicad_tools.export.submission_plan import purchasing_export_digest

        document = json.loads(path.read_bytes())
        checksum = document.pop("kct_export_sha256")
        assert checksum == purchasing_export_digest(document)
        return document

    def test_export_stages_the_per_board_list(self, tmp_path, monkeypatch, local_symbol_project):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert result.success, result.errors
        path = out / "purchasing.json"
        assert result.purchasing_path == path
        assert self._read_exported_list(path) == FUSE_PER_BOARD
        assert path in result.all_files
        assert self._manifest(result)["purchasing.json"] == {
            "sha256": _sha256_file(path),
            "size": path.stat().st_size,
        }
        assert verify_manifest(result.manifest_path) == []
        assert "purchasing.json" in result.readme_path.read_text()
        summary = str(result)
        assert "purchasing.json" in summary
        assert "1 selection(s) pending: 5 x 20 mm cartridge, DC" in summary

    def test_supplementary_rows_leave_bom_and_cpl_byte_identical(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._write_spec(local_symbol_project)
        _, control = self._export(monkeypatch, local_symbol_project, tmp_path / "control")
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        _, treated = self._export(monkeypatch, local_symbol_project, tmp_path / "treated")
        assert control.success and treated.success

        def fabricator_files(result):
            assembly_result = result.assembly_result
            return {
                name: (path.read_bytes(), self._manifest(result)[name])
                for name, path in (
                    ("bom_jlcpcb.csv", assembly_result.bom_path),
                    ("cpl_jlcpcb.csv", assembly_result.pnp_path),
                )
            }

        assert fabricator_files(treated) == fabricator_files(control)
        bom = treated.assembly_result.bom_path.read_text(encoding="utf-8-sig")
        cpl = treated.assembly_result.pnp_path.read_text(encoding="utf-8-sig")
        assert [line.split(",")[0] for line in cpl.splitlines()[1:]] == ["F1", "F2", "F3", "J2"]
        for supplementary in ("cover", "cartridge", "ballast", "cord"):
            assert supplementary not in bom.lower()
            assert supplementary not in cpl.lower()

    @pytest.mark.parametrize("purchasing", ["", "purchasing: []\n"], ids=["absent", "empty"])
    def test_project_without_rows_exports_no_list(
        self, tmp_path, monkeypatch, local_symbol_project, purchasing
    ):
        self._write_spec(local_symbol_project, purchasing)
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert result.success, result.errors
        assert result.purchasing_path is None and result.purchasing_pending == []
        assert not (out / "purchasing.json").exists()
        assert "purchasing.json" not in self._manifest(result)

    @pytest.mark.parametrize("project_zip", [True, False], ids=["published", "direct"])
    def test_rerun_without_the_declaration_withdraws_the_stale_list(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "out"
        _, first = self._export(monkeypatch, local_symbol_project, out)
        assert first.success, first.errors
        assert (out / "purchasing.json").is_file()

        self._write_spec(local_symbol_project)
        _, second = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )

        assert second.success, second.errors
        assert second.purchasing_path is None and second.purchasing_pending == []
        assert not (out / "purchasing.json").exists()
        assert "purchasing.json" not in self._manifest(second)
        assert verify_manifest(second.manifest_path) == []
        assert (out / "bom_jlcpcb.csv").is_file()

    @pytest.mark.parametrize(
        ("row", "fault"),
        [
            ("    quantity: 0\n", "positive whole number"),
            ("    quantity: 1\n    manufacturer: Example Fuse Co\n", "needs both"),
            (
                "    quantity: 1\n    mpn: SYN-CART-AC\n    pending: undecided\n",
                "must not set manufacturer or mpn",
            ),
            (
                "    quantity: 1\n    refs: [F2, F2]\n    pending: undecided\n",
                "repeat a designator",
            ),
        ],
        ids=["nonpositive-quantity", "incomplete-selected-row", "pending-with-part", "bad-refs"],
    )
    def test_invalid_row_refuses_the_export_and_names_it(
        self, tmp_path, monkeypatch, local_symbol_project, row, fault
    ):
        self._write_spec(
            local_symbol_project,
            "purchasing:\n"
            "  - description: Cover\n"
            "    quantity: 3\n"
            "    manufacturer: Example Fuse Co\n"
            "    mpn: SYN-COVER-1\n"
            "  - description: 5 x 20 mm cartridge, DC\n" + row,
        )
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "project.kct" in error
        assert "purchasing row 2" in error and "5 x 20 mm cartridge, DC" in error
        assert fault in error
        assert not out.exists()

    def test_refused_rerun_leaves_the_previous_bundle_intact(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "out"
        _, first = self._export(monkeypatch, local_symbol_project, out)
        assert first.success, first.errors
        before = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}

        (local_symbol_project.parent / "project.kct").write_text(
            "kct_version: '1.0'\nproject:\n  name: Fuse bench controller\n"
            "purchasing:\n  - description: Cover\n    quantity: 3\n"
        )
        _, refused = self._export(monkeypatch, local_symbol_project, out)

        assert not refused.success
        assert {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
        assert verify_manifest(out / "manifest.json") == []

    def test_invalid_spec_elsewhere_refuses_only_when_rows_are_declared(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        broken = "decisions:\n  - topic: unfinished\n"
        self._write_spec(local_symbol_project, broken)
        _, control = self._export(monkeypatch, local_symbol_project, tmp_path / "control")
        assert control.success, control.errors

        self._write_spec(local_symbol_project, broken + FUSE_PURCHASING)
        _, refused = self._export(monkeypatch, local_symbol_project, tmp_path / "treated")

        assert not refused.success
        [error] = refused.errors
        assert "purchasing list" in error and "decisions" in error
        assert not (tmp_path / "treated").exists()

    @pytest.mark.parametrize("project_zip", [False, True])
    @pytest.mark.parametrize("declared", [False, True])
    def test_buyer_file_keeps_its_bytes(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip, declared
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING if declared else "")
        out = tmp_path / "bundle"
        out.mkdir()
        buyer = out / "purchasing.json"
        buyer.write_bytes(b'{"buyer_note":"retain"}')
        _, result = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert buyer.read_bytes() == b'{"buyer_note":"retain"}'
        if declared:
            assert not result.success and "purchasing.json" in str(result.errors)
            assert list(out.iterdir()) == [buyer]
        else:
            assert result.success, result.errors
            assert "purchasing.json" not in self._manifest(result)

    @pytest.mark.parametrize("project_zip", [False, True])
    @pytest.mark.parametrize(
        "declaration",
        ["purchasing: false", "purchasing: {}", "purchasing: [unterminated", "decisions: [{}]"],
    )
    def test_invalid_declaration_preserves_last_bundle(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip, declaration
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, first = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert first.success, first.errors
        before = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
        self._write_spec(local_symbol_project, declaration + "\n")
        _, refused = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert not refused.success and "purchasing" in str(refused.errors).lower()
        assert {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()} == before

    @pytest.mark.parametrize(
        "field,value",
        [
            ("bom_filename", "purchasing.json"),
            ("pnp_filename", "nested/../purchasing.json"),
            ("project_zip_name", "purchasing.json"),
            ("manifest_name", "purchasing.json"),
            ("manifest_name", "Purchasing.JSON"),
            ("gerbers_subdir", "purchasing.json"),
            ("pnp_filename", "purchasing.json/placement.csv"),
        ],
    )
    def test_purchasing_path_conflict_is_reported_before_writing(
        self, tmp_path, monkeypatch, local_symbol_project, field, value
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, result = self._export(monkeypatch, local_symbol_project, out, **{field: value})
        assert not result.success
        assert "purchasing.json" in str(result.errors) and field in str(result.errors)
        assert not out.exists()

    @pytest.mark.parametrize("manifest", [False, True])
    def test_edited_purchasing_list_keeps_last_bundle(
        self, tmp_path, monkeypatch, local_symbol_project, manifest
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out, include_manifest=manifest)
        assert first.success, first.errors
        path = out / "purchasing.json"
        data = path.read_text().replace("SYN-CORD-1", "BUYER-CORD-1")
        path.write_text(data)
        self._write_spec(local_symbol_project)
        _, refused = self._export(monkeypatch, local_symbol_project, out, include_manifest=manifest)
        assert not refused.success and "purchasing.json" in str(refused.errors)
        assert path.read_text() == data

    @pytest.mark.parametrize("field", ["bom_filename", "pnp_filename", "project_zip_name"])
    def test_external_manifest_key_collision_preserves_outputs(
        self, tmp_path, monkeypatch, local_symbol_project, field
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        external = tmp_path / "external" / "purchasing.json"
        external.parent.mkdir()
        external.write_bytes(b"previous")
        _, result = self._export(monkeypatch, local_symbol_project, out, **{field: str(external)})
        assert not result.success and field in str(result.errors)
        assert not out.exists() and external.read_bytes() == b"previous"

    @pytest.mark.parametrize(
        "old,new",
        [
            ("manifest.json", "release.json"),
            ("release.json", "manifest.json"),
            ("manifest.json", "manifest.json"),
        ],
    )
    def test_withdraw_after_manifest_rename_or_removal(
        self, tmp_path, monkeypatch, local_symbol_project, old, new
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out, manifest_name=old)
        assert first.success, first.errors
        if old == new:
            first.manifest_path.unlink()
        self._write_spec(local_symbol_project)
        _, removed = self._export(monkeypatch, local_symbol_project, out, manifest_name=new)
        assert removed.success, removed.errors
        assert not (out / "purchasing.json").exists()
        assert "purchasing.json" not in self._manifest(removed)

    def test_reformatted_generated_list_survives_manifest_removal(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out)
        assert first.success, first.errors
        first.manifest_path.unlink()
        edited = json.dumps(json.loads(first.purchasing_path.read_bytes())).encode()
        first.purchasing_path.write_bytes(edited)
        self._write_spec(local_symbol_project)
        _, result = self._export(monkeypatch, local_symbol_project, out)
        assert not result.success and "differs" in str(result.errors)
        assert first.purchasing_path.read_bytes() == edited

    def test_unmarked_list_without_ownership_evidence_is_preserved(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._write_spec(local_symbol_project)
        out = tmp_path / "bundle"
        out.mkdir()
        buyer = out / "purchasing.json"
        original = json.dumps(FUSE_PER_BOARD).encode()
        buyer.write_bytes(original)
        _, result = self._export(monkeypatch, local_symbol_project, out)
        assert not result.success and "ownership" in str(result.errors)
        assert buyer.read_bytes() == original and list(out.iterdir()) == [buyer]

    @pytest.mark.parametrize("first_manifest", [False, True])
    def test_purchasing_rerun_without_a_manifest(
        self, tmp_path, monkeypatch, local_symbol_project, first_manifest
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, first = self._export(
            monkeypatch, local_symbol_project, out, include_manifest=first_manifest
        )
        assert first.success, first.errors
        self._write_spec(local_symbol_project, FUSE_PURCHASING.replace("SYN-CORD-1", "SYN-CORD-2"))
        _, updated = self._export(monkeypatch, local_symbol_project, out, include_manifest=False)
        assert updated.success, updated.errors
        assert "SYN-CORD-2" in (out / "purchasing.json").read_text()
        self._write_spec(local_symbol_project, "purchasing: []\n")
        _, removed = self._export(monkeypatch, local_symbol_project, out, include_manifest=False)
        assert removed.success and not (out / "purchasing.json").exists()

    @pytest.mark.parametrize("project_zip", [False, True])
    def test_concurrent_buyer_edit_survives_publication(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip
    ):
        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        out = tmp_path / "bundle"
        _, first = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert first.success, first.errors
        manifest = first.manifest_path.read_bytes()
        path = first.purchasing_path
        edited = path.read_bytes().replace(b"SYN-CORD-1", b"BUYER-CORD-1")
        generate = ManufacturingPackage._generate_assembly

        def edit_while_generating(package, candidate, result):
            path.write_bytes(edited)
            return generate(package, candidate, result)

        monkeypatch.setattr(ManufacturingPackage, "_generate_assembly", edit_while_generating)
        self._write_spec(local_symbol_project)
        _, refused = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert not refused.success
        assert path.read_bytes() == edited
        assert first.manifest_path.read_bytes() == manifest

    def test_unreadable_spec_exports_without_the_list(self, tmp_path, monkeypatch, caplog):
        project = tmp_path / "project"
        project.mkdir()
        pcb = project / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project / "board.kicad_sch").write_text("(kicad_sch)")
        (project / "project.kct").write_text("purchasing: [unterminated\n")

        with caplog.at_level("WARNING"):
            _, result = self._export(monkeypatch, pcb, tmp_path / "out")

        assert result.success, result.errors
        assert result.purchasing_path is None
        assert not (tmp_path / "out" / "purchasing.json").exists()
        assert any("purchasing list" in record.message.lower() for record in caplog.records)

    def test_explicit_spec_path_is_used_and_no_spec_disables_the_list(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        spec = tmp_path / "elsewhere.kct"
        spec.write_text("kct_version: '1.0'\nproject:\n  name: Fuse bench controller\n")
        self._write_spec(local_symbol_project, FUSE_PURCHASING)

        _, absent = self._export(
            monkeypatch, local_symbol_project, tmp_path / "elsewhere", spec_path=spec
        )
        _, disabled = self._export(
            monkeypatch, local_symbol_project, tmp_path / "disabled", no_spec=True
        )
        _, found = self._export(monkeypatch, local_symbol_project, tmp_path / "found")

        assert absent.success and disabled.success and found.success
        assert absent.purchasing_path is None and disabled.purchasing_path is None
        assert self._read_exported_list(found.purchasing_path) == FUSE_PER_BOARD

    def test_dry_run_lists_the_file_without_writing(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        from kicad_tools.export import assembly

        self._write_spec(local_symbol_project, FUSE_PURCHASING)
        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)
        out = tmp_path / "out"
        pkg = ManufacturingPackage(
            pcb_path=local_symbol_project,
            manufacturer="jlcpcb",
            config=ManufacturingConfig(include_report=False),
        )

        result = pkg.export(out, dry_run=True)

        assert result.purchasing_path == out / "purchasing.json"
        assert result.purchasing_path in result.all_files
        assert result.purchasing_pending == ["5 x 20 mm cartridge, DC"]
        assert not out.exists()

    @classmethod
    def _land_project(cls, pcb, purchasing):
        """Give the project the switch's wire landing and declare ``purchasing``."""
        pcb.write_text(SWITCH_LAND)
        cls._write_spec(pcb, purchasing)

    def test_export_freezes_the_checked_terminal_map(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """Each landing is checked against the board, then frozen with the row (Issue #10514)."""
        self._land_project(local_symbol_project, FUSE_PURCHASING + SWITCH_ROW + SWITCH_MAP)
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert result.success, result.errors
        assert self._read_exported_list(result.purchasing_path) == SWITCH_PER_BOARD
        assert self._manifest(result)["purchasing.json"] == {
            "sha256": _sha256_file(result.purchasing_path),
            "size": result.purchasing_path.stat().st_size,
        }
        assert verify_manifest(result.manifest_path) == []

    def test_terminal_map_leaves_bom_and_cpl_byte_identical(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """The switch is bought separately: a map changes no fabricator file."""
        self._land_project(local_symbol_project, "purchasing:\n" + SWITCH_ROW)
        _, control = self._export(monkeypatch, local_symbol_project, tmp_path / "control")
        self._land_project(local_symbol_project, "purchasing:\n" + SWITCH_ROW + SWITCH_MAP)
        _, mapped = self._export(monkeypatch, local_symbol_project, tmp_path / "mapped")
        assert control.success and mapped.success

        def fabricator_files(result):
            return [
                (path.read_bytes(), self._manifest(result)[name])
                for name, path in (
                    ("bom_jlcpcb.csv", result.assembly_result.bom_path),
                    ("cpl_jlcpcb.csv", result.assembly_result.pnp_path),
                )
            ]

        assert fabricator_files(mapped) == fabricator_files(control)
        for path in (mapped.assembly_result.bom_path, mapped.assembly_result.pnp_path):
            text = path.read_text(encoding="utf-8-sig").lower()
            assert "toggle" not in text and "syn-toggle-1" not in text
        (item,) = self._read_exported_list(control.purchasing_path)["items"]
        assert item == {key: value for key, value in SWITCH_ITEM.items() if key != "terminals"}

    @pytest.mark.parametrize(
        ("landing", "fault"),
        [
            ("{terminal: 3, ref: SW9, pad: 1, net: VDD_CTRL}\n", "SW9 is not on the board"),
            ("{terminal: 3, ref: SW1, pad: 3, net: VDD_CTRL}\n", "SW1 has no pad 3"),
            (
                "{terminal: 3, ref: SW1, pad: 1, net: ARMED_3V3}\n",
                "SW1 pad 1 carries VDD_CTRL on the board, not ARMED_3V3",
            ),
        ],
        ids=["unknown-reference", "unknown-pad", "other-net"],
    )
    def test_landing_that_disagrees_with_the_board_refuses_the_export(
        self, tmp_path, monkeypatch, local_symbol_project, landing, fault
    ):
        """One reference, pad or net at a time, each fault names row, terminal and landing."""
        # List the landing's reference on the row so the fault is the board's, not the row's.
        row = SWITCH_ROW.replace("refs: [SW1]", "refs: [SW1, SW9]")
        self._land_project(
            local_symbol_project,
            "purchasing:\n" + row + "    terminals:\n      - " + landing,
        )
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "project.kct" in error
        assert "purchasing row 1 (Panel toggle switch for the arm position) terminal '3'" in error
        assert fault in error
        assert not out.exists()

    @pytest.mark.parametrize(
        ("terminals", "fault"),
        [
            (
                "      - {terminal: 2, ref: SW1, pad: 1, net: VDD_CTRL}\n"
                "      - {terminal: 2, ref: SW1, pad: 2, net: ARMED_3V3}\n",
                "terminal '2' is declared more than once: SW1 pad 1 (VDD_CTRL) and "
                "SW1 pad 2 (ARMED_3V3)",
            ),
            (
                "      - {terminal: 3, ref: SW1, pad: 1, net: VDD_CTRL}\n"
                "      - {terminal: 3, unused: true}\n",
                "terminal '3' is declared more than once: SW1 pad 1 (VDD_CTRL) and unused",
            ),
        ],
        ids=["one-terminal-two-nets", "mapped-and-unused"],
    )
    def test_conflicting_terminals_refuse_the_export_and_name_the_row(
        self, tmp_path, monkeypatch, local_symbol_project, terminals, fault
    ):
        self._land_project(
            local_symbol_project, "purchasing:\n" + SWITCH_ROW + "    terminals:\n" + terminals
        )
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "purchasing row 1 (Panel toggle switch for the arm position) terminals" in error
        assert fault in error
        assert not out.exists()

    def test_invalid_terminal_map_keeps_the_previous_bundle(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._land_project(local_symbol_project, "purchasing:\n" + SWITCH_ROW + SWITCH_MAP)
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out)
        assert first.success, first.errors
        before = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}

        self._land_project(
            local_symbol_project,
            "purchasing:\n" + SWITCH_ROW + SWITCH_MAP.replace("net: VDD_CTRL", "net: ARMED_3V3"),
        )
        _, refused = self._export(monkeypatch, local_symbol_project, out)

        assert not refused.success and "not ARMED_3V3" in str(refused.errors)
        assert {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
        assert verify_manifest(out / "manifest.json") == []
        assert self._read_exported_list(out / "purchasing.json") == {
            "schema_version": 1,
            "items": [SWITCH_ITEM],
        }

    def test_mapped_list_follows_a_rerun_and_is_withdrawn(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """The exporter reads back its own mapped rows, then withdraws the list."""
        rewired = SWITCH_MAP.replace(
            "      - terminal: 1\n        unused: true\n",
            "      - terminal: 1\n        ref: SW1\n        pad: 2\n        net: ARMED_3V3\n",
        )
        self._land_project(local_symbol_project, "purchasing:\n" + SWITCH_ROW + SWITCH_MAP)
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out, include_manifest=False)
        assert first.success, first.errors

        self._land_project(local_symbol_project, "purchasing:\n" + SWITCH_ROW + rewired)
        _, updated = self._export(monkeypatch, local_symbol_project, out, include_manifest=False)
        assert updated.success, updated.errors
        assert self._read_exported_list(updated.purchasing_path)["items"][0]["terminals"] == [
            SWITCH_ITEM["terminals"][0],
            SWITCH_ITEM["terminals"][1],
            {"terminal": "1", "ref": "SW1", "pad": "2", "net": "ARMED_3V3"},
        ]

        self._write_spec(local_symbol_project, "purchasing: []\n")
        _, removed = self._export(monkeypatch, local_symbol_project, out, include_manifest=False)
        assert removed.success, removed.errors
        assert not (out / "purchasing.json").exists()

    def test_only_a_mapped_row_reads_the_board(self, tmp_path, monkeypatch, local_symbol_project):
        """Accessory rows add no board read; a map reads the board it is checked against."""
        from kicad_tools.exceptions import ParseError
        from kicad_tools.schema.pcb import PCB

        reads = []
        load = PCB.load

        def spy(path):
            reads.append(Path(path).name)
            return load(path)

        monkeypatch.setattr(PCB, "load", spy)
        local_symbol_project.write_text(SWITCH_LAND)

        def export(label, purchasing):
            self._write_spec(local_symbol_project, purchasing)
            before = len(reads)
            _, result = self._export(monkeypatch, local_symbol_project, tmp_path / label)
            assert result.success, result.errors
            return reads[before:]

        accessory = export("accessory", FUSE_PURCHASING)
        mapped = export("mapped", "purchasing:\n" + SWITCH_ROW + SWITCH_MAP)

        assert len(mapped) == len(accessory) + 1

        def unreadable(path):
            raise ParseError("Unexpected end of input")

        monkeypatch.setattr(PCB, "load", unreadable)
        _, refused = self._export(monkeypatch, local_symbol_project, tmp_path / "refused")

        assert not refused.success
        [error] = refused.errors
        assert "purchasing list" in error and "board.kicad_pcb" in error
        assert not (tmp_path / "refused").exists()

    def test_dry_run_refuses_an_invalid_terminal_map(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        from kicad_tools.export import assembly

        self._land_project(
            local_symbol_project,
            "purchasing:\n" + SWITCH_ROW + SWITCH_MAP.replace("net: VDD_CTRL", "net: ARMED_3V3"),
        )
        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)
        pkg = ManufacturingPackage(
            pcb_path=local_symbol_project,
            manufacturer="jlcpcb",
            config=ManufacturingConfig(include_report=False),
        )
        out = tmp_path / "out"

        result = pkg.export(out, dry_run=True)

        assert not result.success and "terminal '3'" in str(result.errors)
        assert not out.exists()

    @pytest.mark.skipif(find_kicad_cli() is None, reason="Native KiCad CLI is not installed")
    def test_real_assembly_output_is_untouched_by_purchasing_rows(self, tmp_path):
        """The real BOM/CPL pipeline sees no supplementary row, whatever the spec declares."""
        design = tmp_path / "board" / "output"
        shutil.copytree(Path(__file__).parent / "fixtures" / "project_archive_10108", design)
        spec = design.parent / "project.kct"
        spec.write_text("kct_version: '1.0'\nproject:\n  name: t\n")

        def export(bundle):
            config = ManufacturingConfig(
                output_dir=bundle,
                include_gerbers=False,
                include_report=False,
                silk_fix=False,
                emit_drc_constraints=False,
                auto_lcsc=False,
                preflight=PreflightConfig(skip_all=True),
            )
            result = ManufacturingPackage(
                design / "board_v07.kicad_pcb", design / "board.kicad_sch", config=config
            ).export()
            assert result.success, result.errors
            return result

        control = export(tmp_path / "control")
        spec.write_text(
            spec.read_text() + "purchasing:\n"
            "  - description: Heatsink for the regulator\n"
            "    quantity: 1\n"
            "    refs: [R1]\n"
            "    manufacturer: Example\n"
            "    mpn: SYN-HS-1\n"
            "  - description: Mounting bracket\n"
            "    quantity: 2\n"
            "    pending: finish still to be chosen\n"
        )
        treated = export(tmp_path / "treated")

        for name in ("bom_jlcpcb.csv", "cpl_jlcpcb.csv"):
            assert (tmp_path / "treated" / name).read_bytes() == (
                tmp_path / "control" / name
            ).read_bytes()
        rows = list(
            csv.reader(io.StringIO(treated.assembly_result.pnp_path.read_text("utf-8-sig")))
        )
        assert [row[0] for row in rows[1:]] == ["R1", "R2"]
        assert verify_manifest(treated.manifest_path) == []
        assert self._read_exported_list(treated.purchasing_path) == {
            "schema_version": 1,
            "items": [
                {
                    "description": "Heatsink for the regulator",
                    "per_board": 1,
                    "refs": ["R1"],
                    "status": "selected",
                    "manufacturer": "Example",
                    "mpn": "SYN-HS-1",
                },
                {
                    "description": "Mounting bracket",
                    "per_board": 2,
                    "refs": [],
                    "status": "pending",
                    "pending": "finish still to be chosen",
                },
            ],
        }
        assert control.purchasing_path is None
        assert not (tmp_path / "control" / "purchasing.json").exists()

    @pytest.mark.skipif(find_kicad_cli() is None, reason="Native KiCad CLI is not installed")
    def test_real_pipeline_sees_no_terminal_map(self, tmp_path):
        """The real BOM/CPL pipeline sees no terminal map; the real board still checks it (Issue #10514)."""
        design = tmp_path / "board" / "output"
        shutil.copytree(Path(__file__).parent / "fixtures" / "project_archive_10108", design)
        spec = design.parent / "project.kct"
        row = (
            "purchasing:\n"
            "  - description: Chassis network wired to R1's landings\n"
            "    quantity: 1\n"
            "    refs: [R1]\n"
            "    manufacturer: Example\n"
            "    mpn: SYN-NETWORK-1\n"
        )

        def export(label, purchasing):
            spec.write_text("kct_version: '1.0'\nproject:\n  name: t\n" + purchasing)
            config = ManufacturingConfig(
                output_dir=tmp_path / label,
                include_gerbers=False,
                include_report=False,
                silk_fix=False,
                emit_drc_constraints=False,
                auto_lcsc=False,
                preflight=PreflightConfig(skip_all=True),
            )
            return ManufacturingPackage(
                design / "board_v07.kicad_pcb", design / "board.kicad_sch", config=config
            ).export()

        control = export("control", row)
        mapped = export(
            "mapped",
            row + "    terminals:\n"
            "      - {terminal: B, ref: R1, pad: 1, net: VCC}\n"
            "      - {terminal: A, ref: R1, pad: 2, net: GND}\n"
            "      - {terminal: C, unused: true}\n",
        )
        assert control.success and mapped.success, (control.errors, mapped.errors)

        for name in ("bom_jlcpcb.csv", "cpl_jlcpcb.csv"):
            assert (tmp_path / "mapped" / name).read_bytes() == (
                tmp_path / "control" / name
            ).read_bytes()
        placement = list(
            csv.reader(io.StringIO(mapped.assembly_result.pnp_path.read_text("utf-8-sig")))
        )
        assert [cells[0] for cells in placement[1:]] == ["R1", "R2"]
        assert self._read_exported_list(mapped.purchasing_path)["items"][0]["terminals"] == [
            {"terminal": "B", "ref": "R1", "pad": "1", "net": "VCC"},
            {"terminal": "A", "ref": "R1", "pad": "2", "net": "GND"},
            {"terminal": "C", "unused": True},
        ]
        assert verify_manifest(mapped.manifest_path) == []

        refused = export(
            "refused", row + "    terminals:\n      - {terminal: B, ref: R1, pad: 1, net: GND}\n"
        )

        assert not refused.success
        assert "R1 pad 1 carries VCC on the board, not GND" in str(refused.errors)
        assert not (tmp_path / "refused").exists()

    def test_landing_on_a_footprint_the_row_does_not_declare_keeps_the_previous_bundle(
        self, tmp_path
    ):
        """R1 and R2 both have pad 1 on VCC, so only the row can tell them apart (Issue #10582)."""
        design = tmp_path / "board" / "output"
        shutil.copytree(Path(__file__).parent / "fixtures" / "project_archive_10108", design)
        spec = design.parent / "project.kct"

        def row(refs):
            return (
                "purchasing:\n"
                "  - description: Chassis network wired to two landings\n"
                "    quantity: 1\n"
                f"    refs: {refs}\n"
                "    manufacturer: Example\n"
                "    mpn: SYN-NETWORK-1\n"
                "    terminals:\n"
                "      - {terminal: 3, ref: R1, pad: 1, net: VCC}\n"
                "      - {terminal: 1, ref: R2, pad: 1, net: VCC}\n"
                "      - {terminal: 2, unused: true}\n"
            )

        def export(purchasing, out_dir):
            spec.write_text("kct_version: '1.0'\nproject:\n  name: t\n" + purchasing)
            config = ManufacturingConfig(
                output_dir=out_dir,
                include_gerbers=False,
                include_report=False,
                silk_fix=False,
                emit_drc_constraints=False,
                auto_lcsc=False,
                preflight=PreflightConfig(skip_all=True),
            )
            return ManufacturingPackage(
                design / "board_v07.kicad_pcb", design / "board.kicad_sch", config=config
            ).export()

        bundle = tmp_path / "bundle"
        valid = export(row("[R2, R1]"), bundle)
        assert valid.success, valid.errors
        (item,) = self._read_exported_list(valid.purchasing_path)["items"]
        assert item["refs"] == ["R2", "R1"] and item["per_board"] == 1
        assert {"terminal": "3", "ref": "R1", "pad": "1", "net": "VCC"} in item["terminals"]
        before = {p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

        refused = export(row("[R2]"), bundle)

        assert not refused.success
        [error] = refused.errors
        assert (
            "purchasing row 1 (Chassis network wired to two landings): "
            "terminal '3' maps to R1, which is not among the row's declared refs (R2)"
        ) in error
        assert {
            p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()
        } == before
        assert verify_manifest(bundle / "manifest.json") == []

        # An omitted refs list declares nothing to compare, so the PCB check alone decides.
        undeclared = export(row("[]").replace("    refs: []\n", ""), tmp_path / "undeclared")
        assert undeclared.success, undeclared.errors

    @pytest.mark.parametrize(
        ("layers", "net_clause", "fault"),
        [
            ('"F.Paste"', '(net 1 "no net")', "has no copper"),
            ('"F.Cu" "F.Paste"', "", "is unconnected"),
        ],
        ids=["paste-only", "unconnected"],
    )
    def test_invalid_pad_preserves_named_net_handoff(
        self, tmp_path, monkeypatch, local_symbol_project, layers, net_clause, fault
    ):
        purchasing = "purchasing:\n" + SWITCH_ROW + SWITCH_MAP.replace("VDD_CTRL", "no net")
        self._write_spec(local_symbol_project, purchasing)
        board = SWITCH_LAND.replace("VDD_CTRL", "no net").replace(
            "thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)",
            "smd rect (at -2.5 0) (size 1.7 1.7)",
        )
        pad = '(layers "*.Cu" "*.Mask") (net 1 "no net")'
        assert board.count(pad) == 1
        local_symbol_project.write_text(
            board.replace(pad, '(layers "F.Cu" "F.Paste") (net 1 "no net")')
        )
        bundle = tmp_path / "bundle"
        _, valid = self._export(monkeypatch, local_symbol_project, bundle)
        assert valid.success, valid.errors
        terminals = self._read_exported_list(valid.purchasing_path)["items"][0]["terminals"]
        assert {"terminal": "3", "ref": "SW1", "pad": "1", "net": "no net"} in terminals
        before = {p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

        local_symbol_project.write_text(board.replace(pad, f"(layers {layers}) {net_clause}"))
        _, refused = self._export(monkeypatch, local_symbol_project, bundle)
        assert not refused.success
        assert f"SW1 pad 1 {fault}" in refused.errors[0]
        assert {
            p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()
        } == before
        assert verify_manifest(valid.manifest_path) == []

    def test_multi_pad_landing_checks_every_physical_pad(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """Every physical pad of a mapped landing must agree with the declared net."""
        net_numbers = {"": 0, "VDD_CTRL": 1, "ARMED_3V3": 2}
        pad_one = (
            '    (pad "1" thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)\n'
            '      (layers "*.Cu" "*.Mask") (net 1 "VDD_CTRL"))'
        )

        def two_pad_board(first_net: str, second_net: str) -> str:
            replacement = (
                f'    (pad "1" thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)\n'
                f'      (layers "*.Cu" "*.Mask") (net {net_numbers[first_net]} "{first_net}"))\n'
                f'    (pad "1" thru_hole rect (at -2.5 5) (size 1.7 1.7) (drill 1)\n'
                f'      (layers "*.Cu" "*.Mask") (net {net_numbers[second_net]} "{second_net}"))'
            )
            return SWITCH_LAND.replace(pad_one, replacement, 1)

        purchasing = "purchasing:\n" + SWITCH_ROW + SWITCH_MAP
        local_symbol_project.write_text(two_pad_board("VDD_CTRL", "VDD_CTRL"))
        self._write_spec(local_symbol_project, purchasing)
        bundle = tmp_path / "bundle"
        _, valid = self._export(monkeypatch, local_symbol_project, bundle)

        assert valid.success, valid.errors
        assert self._read_exported_list(valid.purchasing_path) == {
            "schema_version": 1,
            "items": [SWITCH_ITEM],
        }
        assert verify_manifest(valid.manifest_path) == []
        before = {p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

        for label, nets, observed in (
            ("declared-first", ("VDD_CTRL", "ARMED_3V3"), "VDD_CTRL and ARMED_3V3"),
            ("declared-second", ("ARMED_3V3", "VDD_CTRL"), "ARMED_3V3 and VDD_CTRL"),
            ("second-unconnected", ("VDD_CTRL", ""), "VDD_CTRL and (unconnected)"),
        ):
            local_symbol_project.write_text(two_pad_board(*nets))
            fresh = tmp_path / label
            _, refused = self._export(monkeypatch, local_symbol_project, fresh)
            assert not refused.success
            [error] = refused.errors
            assert (
                "purchasing row 1 (Panel toggle switch for the arm position) terminal '3'" in error
            )
            assert "SW1 pad 1" in error
            assert observed in error
            assert not fresh.exists()

        # Re-exporting a mixed landing whose first pad matches must preserve a valid bundle.
        local_symbol_project.write_text(two_pad_board("VDD_CTRL", "ARMED_3V3"))
        _, over_valid = self._export(monkeypatch, local_symbol_project, bundle)
        assert not over_valid.success
        [over_error] = over_valid.errors
        assert (
            "purchasing row 1 (Panel toggle switch for the arm position) terminal '3'" in over_error
        )
        assert "SW1 pad 1" in over_error
        assert "VDD_CTRL and ARMED_3V3" in over_error
        assert {
            p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()
        } == before
        assert verify_manifest(bundle / "manifest.json") == []
        assert self._read_exported_list(bundle / "purchasing.json") == {
            "schema_version": 1,
            "items": [SWITCH_ITEM],
        }

        # Duplicate footprint instances sharing the reference cannot hide a conflicting net.
        second_fp = (
            '  (footprint "Connector:WireLand_2pin"\n'
            '    (layer "F.Cu")\n'
            '    (uuid "00000000-0000-0000-0000-0000000000b1")\n'
            "    (at 25 25)\n"
            '    (property "Reference" "SW1"\n'
            '      (at 0 -1.5 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-0000000000b2"))\n'
            '    (pad "1" thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)\n'
            '      (layers "*.Cu" "*.Mask") (net 2 "ARMED_3V3"))\n'
            "  )\n)"
        )
        local_symbol_project.write_text(SWITCH_LAND[:-2] + second_fp + "\n")
        _, dup_refused = self._export(monkeypatch, local_symbol_project, tmp_path / "dup")
        assert not dup_refused.success
        assert "VDD_CTRL and ARMED_3V3" in dup_refused.errors[0]
        assert not (tmp_path / "dup").exists()

        # A bare non-plated hole has no copper to carry a net.
        npth = SWITCH_LAND.replace(
            '    (pad "1" thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)\n'
            '      (layers "*.Cu" "*.Mask") (net 1 "VDD_CTRL"))',
            '    (pad "1" np_thru_hole circle (at -2.5 0) (size 1.7 1.7) (drill 1)\n'
            '      (layers "*.Mask") (net 1 "VDD_CTRL"))',
            1,
        )
        local_symbol_project.write_text(npth)
        _, npth_refused = self._export(monkeypatch, local_symbol_project, tmp_path / "npth")
        assert not npth_refused.success
        assert "SW1 pad 1 has no copper" in npth_refused.errors[0]
        assert not (tmp_path / "npth").exists()

    @pytest.mark.skipif(find_kicad_cli() is None, reason="Native KiCad CLI is not installed")
    def test_real_pipeline_rejects_mixed_pad_landing_in_both_orders(self, tmp_path):
        """Real manufacturing export with normal preflight checks every physical pad of R1.1."""
        design = tmp_path / "board" / "output"
        shutil.copytree(Path(__file__).parent / "fixtures" / "project_archive_10108", design)
        pcb = design / "board_v07.kicad_pcb"
        base_pcb = pcb.read_text()
        net_numbers = {"VCC": 1, "GND": 2}
        original_pad = (
            '\t\t(pad "1" smd roundrect\n'
            "\t\t\t(at -1.25 0)\n"
            "\t\t\t(size 1.2 1.4)\n"
            '\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")\n'
            "\t\t\t(roundrect_rratio 0.25)\n"
            '\t\t\t(pintype "passive")\n'
            '\t\t\t(uuid "abababab-0000-4000-8000-000000000011")\n'
            '\t\t\t(net 1 "VCC")\n'
            "\t\t)"
        )
        assert base_pcb.count(original_pad) == 1

        def write_r1_pads(first_net: str, second_net: str) -> None:
            replacement = (
                '\t\t(pad "1" smd roundrect\n'
                "\t\t\t(at -1.25 0)\n"
                "\t\t\t(size 1.2 1.4)\n"
                '\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")\n'
                "\t\t\t(roundrect_rratio 0.25)\n"
                '\t\t\t(pintype "passive")\n'
                '\t\t\t(uuid "abababab-0000-4000-8000-000000000011")\n'
                f'\t\t\t(net {net_numbers[first_net]} "{first_net}")\n'
                "\t\t)\n"
                '\t\t(pad "1" smd roundrect\n'
                "\t\t\t(at -1.25 5)\n"
                "\t\t\t(size 1.2 1.4)\n"
                '\t\t\t(layers "F.Cu" "F.Paste" "F.Mask")\n'
                "\t\t\t(roundrect_rratio 0.25)\n"
                '\t\t\t(pintype "passive")\n'
                '\t\t\t(uuid "abababab-0000-4000-8000-000000000019")\n'
                f'\t\t\t(net {net_numbers[second_net]} "{second_net}")\n'
                "\t\t)"
            )
            pcb.write_text(base_pcb.replace(original_pad, replacement, 1))

        (design.parent / "project.kct").write_text(
            "kct_version: '1.0'\n"
            "project:\n"
            "  name: t\n"
            "purchasing:\n"
            "  - description: Chassis network wired to R1's landings\n"
            "    quantity: 1\n"
            "    refs: [R1]\n"
            "    manufacturer: Example\n"
            "    mpn: SYN-NETWORK-1\n"
            "    terminals:\n"
            "      - {terminal: B, ref: R1, pad: 1, net: VCC}\n"
        )

        def run_export(out_dir: Path):
            config = ManufacturingConfig(
                output_dir=out_dir,
                include_gerbers=False,
                include_report=False,
                silk_fix=False,
                emit_drc_constraints=False,
                auto_lcsc=False,
            )
            return ManufacturingPackage(pcb, design / "board.kicad_sch", config=config).export()

        bundle = tmp_path / "bundle"
        write_r1_pads("VCC", "VCC")
        same_net = run_export(bundle)
        assert same_net.success, same_net.errors
        assert self._read_exported_list(same_net.purchasing_path)["items"][0]["terminals"] == [
            {"terminal": "B", "ref": "R1", "pad": "1", "net": "VCC"}
        ]
        assert verify_manifest(same_net.manifest_path) == []
        before = {p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

        write_r1_pads("VCC", "GND")
        vcc_first = run_export(bundle)
        assert not vcc_first.success
        [vcc_err] = vcc_first.errors
        assert "purchasing row 1 (Chassis network wired to R1's landings) terminal 'B'" in vcc_err
        assert "R1 pad 1" in vcc_err
        assert "VCC and GND" in vcc_err
        assert {
            p.relative_to(bundle): p.read_bytes() for p in bundle.rglob("*") if p.is_file()
        } == before
        assert verify_manifest(bundle / "manifest.json") == []

        fresh = tmp_path / "gnd-first"
        write_r1_pads("GND", "VCC")
        gnd_first = run_export(fresh)
        assert not gnd_first.success
        [gnd_err] = gnd_first.errors
        assert "purchasing row 1 (Chassis network wired to R1's landings) terminal 'B'" in gnd_err
        assert "R1 pad 1" in gnd_err
        assert "GND and VCC" in gnd_err
        assert not fresh.exists()


#: Board 00's R1.1 (VCC) and R1.2 (LED_ANODE) stand in for the controller's two
#: landings (Issue #11188); SW1 is a wire land a terminal map still checks.
HARNESS_LAND = """\
(kicad_pcb
  (version 20241229)
  (generator "kct")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "VCC")
  (net 2 "LED_ANODE")
  (net 3 "VDD_CTRL")
  (footprint "Resistor_SMD:R_0603"
    (layer "F.Cu")
    (uuid "00000000-0000-0000-0000-00000000000c1")
    (at 25 20)
    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-00000000000c2"))
    (pad "1" smd roundrect (at -0.75 0) (size 0.8 0.75) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "VCC"))
    (pad "2" smd roundrect (at 0.75 0) (size 0.8 0.75) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "LED_ANODE"))
  )
  (footprint "Connector:WireLand_2pin"
    (layer "F.Cu")
    (uuid "00000000-0000-0000-0000-00000000000c3")
    (at 45 20)
    (property "Reference" "SW1" (at 0 -1.5 0) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-00000000000c4"))
    (pad "1" thru_hole rect (at -2.5 0) (size 1.7 1.7) (drill 1)
      (layers "*.Cu" "*.Mask") (net 3 "VDD_CTRL"))
  )
)
"""


def harness_wire(first, second):
    """One ``harness.wires`` entry as YAML, for the Issue #11188 declarations below."""
    return f"    - ends:\n        - {{{first}}}\n        - {{{second}}}\n"


class TestHarnessWireList:
    """The point-to-point wire list between purchased parts (Issue #11188)."""

    # Synthetic purchasing identifiers only: nothing here names a real product.
    CUTOUT_ROW = (
        "  - id: cutout\n"
        "    description: Normally closed manual-reset thermal cutout\n"
        "    quantity: 1\n"
        "    manufacturer: Example Thermal Co\n"
        "    mpn: SYN-THERMO-1\n"
        "    terminals:\n"
        '      - {terminal: "1", harness: true}\n'
        '      - {terminal: "2", harness: true}\n'
    )
    RESISTOR_ROW = (
        "  - id: resistor\n"
        "    description: Chassis resistor, wire wound\n"
        "    quantity: 1\n"
        "    manufacturer: Example Resistor Co\n"
        "    mpn: SYN-CHASSIS-R-1\n"
        "    terminals:\n"
        '      - {terminal: "1", harness: true}\n'
        '      - {terminal: "2", harness: true}\n'
    )
    HEATSINK_ROW = (
        "  - id: heatsink\n"
        "    description: Heatsink for the controller\n"
        "    quantity: 1\n"
        "    manufacturer: Example Thermal Co\n"
        "    mpn: SYN-HS-1\n"
        "    terminals:\n"
        "      - {terminal: earth, harness: true}\n"
    )
    RECEPTACLE_ROW = "  - description: Receptacle housing\n    quantity: 2\n    pending: keying still to be chosen\n"
    ROWS = CUTOUT_ROW + RESISTOR_ROW + HEATSINK_ROW + RECEPTACLE_ROW
    #: The same four purchases with no harness terminals: the control.
    PLAIN_ROWS = (
        "  - description: Normally closed manual-reset thermal cutout\n"
        "    quantity: 1\n    manufacturer: Example Thermal Co\n    mpn: SYN-THERMO-1\n"
        "  - description: Chassis resistor, wire wound\n"
        "    quantity: 1\n    manufacturer: Example Resistor Co\n    mpn: SYN-CHASSIS-R-1\n"
        "  - description: Heatsink for the controller\n"
        "    quantity: 1\n    manufacturer: Example Thermal Co\n    mpn: SYN-HS-1\n"
        + RECEPTACLE_ROW
    )

    TO_CUTOUT = harness_wire('ref: R1, pad: "1", net: VCC', 'item: cutout, terminal: "1"')
    MIDDLE = harness_wire('item: cutout, terminal: "2"', 'item: resistor, terminal: "1"')
    FROM_RESISTOR = harness_wire(
        'item: resistor, terminal: "2"', 'ref: R1, pad: "2", net: LED_ANODE'
    )
    EARTH_BOND = harness_wire("item: heatsink, terminal: earth", "chassis: protective-earth")
    CHASSIS = "  chassis:\n    - name: protective-earth\n      description: M4 earth stud on the chassis\n"
    SERIES = (
        "  series:\n    - name: Fused line through the cutout and the resistor\n      path:\n"
        '        - {ref: R1, pad: "1"}\n        - {item: cutout}\n'
        '        - {item: resistor}\n        - {ref: R1, pad: "2"}\n'
    )
    PATH_NAME = "series path 'Fused line through the cutout and the resistor'"
    #: What the export freezes, in the declaration's order (minus its checksum).
    PER_BOARD = {
        "schema_version": 1,
        "parts": [
            {
                "item": "cutout",
                "description": "Normally closed manual-reset thermal cutout",
                "per_board": 1,
                "refs": [],
                "status": "selected",
                "manufacturer": "Example Thermal Co",
                "mpn": "SYN-THERMO-1",
                "terminals": ["1", "2"],
            },
            {
                "item": "resistor",
                "description": "Chassis resistor, wire wound",
                "per_board": 1,
                "refs": [],
                "status": "selected",
                "manufacturer": "Example Resistor Co",
                "mpn": "SYN-CHASSIS-R-1",
                "terminals": ["1", "2"],
            },
            {
                "item": "heatsink",
                "description": "Heatsink for the controller",
                "per_board": 1,
                "refs": [],
                "status": "selected",
                "manufacturer": "Example Thermal Co",
                "mpn": "SYN-HS-1",
                "terminals": ["earth"],
            },
        ],
        "chassis": [{"name": "protective-earth", "description": "M4 earth stud on the chassis"}],
        "wires": [
            {
                "ends": [
                    {"kind": "pcb", "ref": "R1", "pad": "1", "net": "VCC"},
                    {"kind": "purchased", "item": "cutout", "terminal": "1"},
                ]
            },
            {
                "ends": [
                    {"kind": "purchased", "item": "cutout", "terminal": "2"},
                    {"kind": "purchased", "item": "resistor", "terminal": "1"},
                ]
            },
            {
                "ends": [
                    {"kind": "purchased", "item": "resistor", "terminal": "2"},
                    {"kind": "pcb", "ref": "R1", "pad": "2", "net": "LED_ANODE"},
                ]
            },
            {
                "ends": [
                    {"kind": "purchased", "item": "heatsink", "terminal": "earth"},
                    {"kind": "chassis", "name": "protective-earth"},
                ]
            },
        ],
        "series": [
            {
                "name": "Fused line through the cutout and the resistor",
                "path": [
                    {"kind": "pcb", "ref": "R1", "pad": "1"},
                    {"kind": "purchased", "item": "cutout"},
                    {"kind": "purchased", "item": "resistor"},
                    {"kind": "pcb", "ref": "R1", "pad": "2"},
                ],
            }
        ],
    }

    @classmethod
    def _harness(cls, wires=(TO_CUTOUT, MIDDLE, FROM_RESISTOR, EARTH_BOND), series=True):
        return (
            "harness:\n"
            + cls.CHASSIS
            + "  wires:\n"
            + "".join(wires)
            + (cls.SERIES if series else "")
        )

    @classmethod
    def _write_spec(cls, pcb, purchasing="", harness=""):
        (pcb.parent / "project.kct").write_text(
            "kct_version: '1.0'\nproject:\n  name: Charge controller\n" + purchasing + harness
        )

    @classmethod
    def _land(cls, pcb, purchasing="", harness=""):
        pcb.write_text(HARNESS_LAND)
        cls._write_spec(pcb, purchasing, harness)

    @staticmethod
    def _export(monkeypatch, pcb, out_dir, **config):
        from kicad_tools.export import assembly

        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)
        config = ManufacturingConfig(
            include_report=False, preflight=PreflightConfig(skip_all=True), **config
        )
        pkg = ManufacturingPackage(pcb_path=pcb, manufacturer="jlcpcb", config=config)
        return pkg, pkg.export(out_dir)

    @staticmethod
    def _manifest(result):
        return json.loads(result.manifest_path.read_text())["files"]

    @staticmethod
    def _read_wire_list(path):
        from kicad_tools.export.submission_plan import export_document_digest

        document = json.loads(path.read_bytes())
        checksum = document.pop("kct_export_sha256")
        assert checksum == export_document_digest(document)
        return document

    @staticmethod
    def _fabricator_files(result):
        assembly_result = result.assembly_result
        return [
            (path.read_bytes(), TestHarnessWireList._manifest(result)[name])
            for name, path in (
                ("bom_jlcpcb.csv", assembly_result.bom_path),
                ("cpl_jlcpcb.csv", assembly_result.pnp_path),
            )
        ]

    def test_export_stages_the_wire_list_beside_the_purchasing_list(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert result.success, result.errors
        path = out / "harness.json"
        assert result.harness_path == path and result.harness_wires == 4
        assert self._read_wire_list(path) == self.PER_BOARD
        assert path in result.all_files
        assert self._manifest(result)["harness.json"] == {
            "sha256": _sha256_file(path),
            "size": path.stat().st_size,
        }
        assert verify_manifest(result.manifest_path) == []
        # The purchasing list is unchanged by the harness: it carries the four
        # rows, and the harness terminals, which land nowhere, stay out of it.
        assert TestPurchasingList._read_exported_list(result.purchasing_path) == {
            "schema_version": 1,
            "items": [
                {
                    "description": description,
                    "per_board": 1,
                    "refs": [],
                    "status": "selected",
                    "manufacturer": manufacturer,
                    "mpn": mpn,
                }
                for description, manufacturer, mpn in (
                    (
                        "Normally closed manual-reset thermal cutout",
                        "Example Thermal Co",
                        "SYN-THERMO-1",
                    ),
                    ("Chassis resistor, wire wound", "Example Resistor Co", "SYN-CHASSIS-R-1"),
                    ("Heatsink for the controller", "Example Thermal Co", "SYN-HS-1"),
                )
            ]
            + [
                {
                    "description": "Receptacle housing",
                    "per_board": 2,
                    "refs": [],
                    "status": "pending",
                    "pending": "keying still to be chosen",
                }
            ],
        }
        readme = result.readme_path.read_text()
        assert "harness.json" in readme and "Harness wire list" in readme
        assert "4 wire(s)" in readme
        summary = str(result)
        assert "harness.json" in summary and "4 wire(s)" in summary

    def test_off_board_wire_identifies_both_purchased_ends(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """The assembler's instructions name each end of the cutout-to-resistor wire."""
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        _, result = self._export(monkeypatch, local_symbol_project, tmp_path / "out")
        assert result.success, result.errors

        middle = self._read_wire_list(result.harness_path)["wires"][1]["ends"]
        assert middle == [
            {"kind": "purchased", "item": "cutout", "terminal": "2"},
            {"kind": "purchased", "item": "resistor", "terminal": "1"},
        ]
        parts = {part["item"]: part for part in self._read_wire_list(result.harness_path)["parts"]}
        assert parts["cutout"]["mpn"] == "SYN-THERMO-1"
        assert parts["resistor"]["mpn"] == "SYN-CHASSIS-R-1"
        for supplementary in ("cutout", "resistor", "heatsink", "SYN-THERMO-1"):
            for path in (
                result.assembly_result.bom_path,
                result.assembly_result.pnp_path,
            ):
                assert supplementary not in path.read_text(encoding="utf-8-sig").lower()

    def test_harness_leaves_bom_and_cpl_byte_identical(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.PLAIN_ROWS)
        _, control = self._export(monkeypatch, local_symbol_project, tmp_path / "control")
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        _, treated = self._export(monkeypatch, local_symbol_project, tmp_path / "treated")
        assert control.success and treated.success, (control.errors, treated.errors)

        assert self._fabricator_files(treated) == self._fabricator_files(control)
        assert control.harness_path is None and not (tmp_path / "control" / "harness.json").exists()
        assert "harness.json" not in self._manifest(control)

    @pytest.mark.parametrize("project_zip", [False, True], ids=["direct", "published"])
    def test_series_path_faults_identify_the_broken_requirement(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip
    ):
        """Removing the middle wire, or bypassing the cutout, each names the path."""
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        _, control = self._export(
            monkeypatch, local_symbol_project, tmp_path / "control", include_project_zip=project_zip
        )
        assert control.success, control.errors

        missing_middle = self._harness(wires=(self.TO_CUTOUT, self.FROM_RESISTOR, self.EARTH_BOND))
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, missing_middle)
        _, broken = self._export(
            monkeypatch, local_symbol_project, tmp_path / "missing", include_project_zip=project_zip
        )
        assert not broken.success
        [error] = broken.errors
        assert "project.kct" in error and "harness wire list" in error
        assert (
            f"{self.PATH_NAME} is broken between cutout and resistor: no harness wire joins them"
            in error
        )
        assert not (tmp_path / "missing").exists()

        bypass = harness_wire('ref: R1, pad: "1", net: VCC', 'ref: R1, pad: "2", net: LED_ANODE')
        self._land(
            local_symbol_project,
            "purchasing:\n" + self.ROWS,
            self._harness(
                wires=(self.TO_CUTOUT, self.MIDDLE, self.FROM_RESISTOR, self.EARTH_BOND, bypass)
            ),
        )
        _, shorted = self._export(
            monkeypatch, local_symbol_project, tmp_path / "bypass", include_project_zip=project_zip
        )
        assert not shorted.success
        # One fault: the earth bond beside the path is a separate connection.
        [error] = shorted.errors
        assert (
            f"harness wire 5 (R1 pad 1 (VCC) to R1 pad 2 (LED_ANODE)) bypasses cutout, resistor "
            f"in {self.PATH_NAME}" in error
        )
        assert not (tmp_path / "bypass").exists()

    @pytest.mark.parametrize(
        ("wires", "fault"),
        [
            (
                (
                    TO_CUTOUT,
                    MIDDLE,
                    FROM_RESISTOR,
                    EARTH_BOND,
                    harness_wire('item: cutout, terminal: "3"', "chassis: protective-earth"),
                ),
                "harness wire 5 ends at terminal '3' of item 'cutout' (purchasing row 1, "
                "Normally closed manual-reset thermal cutout), which declares no such terminal",
            ),
            (
                (
                    TO_CUTOUT,
                    MIDDLE,
                    FROM_RESISTOR,
                    EARTH_BOND,
                    harness_wire("item: cutoff, terminal: 1", "chassis: protective-earth"),
                ),
                "harness wire 5 ends at item 'cutoff', which no purchasing row declares as its id",
            ),
            (
                (
                    TO_CUTOUT,
                    MIDDLE,
                    FROM_RESISTOR,
                    EARTH_BOND,
                    harness_wire("item: heatsink, terminal: earth", "chassis: pe"),
                ),
                "harness wire 5 ends at chassis point 'pe', which harness.chassis does not declare",
            ),
        ],
        ids=["unknown-tab", "unknown-item", "unknown-chassis-point"],
    )
    def test_wire_that_names_nothing_declared_refuses_the_export_and_names_the_wire(
        self, tmp_path, monkeypatch, local_symbol_project, wires, fault
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness(wires=wires))
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "harness wire list cannot be read" in error and fault in error
        assert not out.exists()

    def test_ambiguous_identifier_refuses_the_export_and_names_the_wire(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        twice = self.RECEPTACLE_ROW.replace(
            "  - description: Receptacle housing\n",
            "  - id: cutout\n    description: Receptacle housing\n",
        )
        self._land(
            local_symbol_project,
            "purchasing:\n" + self.CUTOUT_ROW + self.RESISTOR_ROW + self.HEATSINK_ROW + twice,
            self._harness(),
        )
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert (
            "harness wire 1 ends at item 'cutout', declared by purchasing row 1 (Normally closed "
            "manual-reset thermal cutout) and purchasing row 4 (Receptacle housing); the id is ambiguous"
            in error
        )
        assert "harness wire 2 ends at item 'cutout'" in error
        assert not out.exists()

    @pytest.mark.parametrize(
        ("end", "fault"),
        [
            ('ref: SW9, pad: "1", net: VCC', "harness wire 1: SW9 is not on the board"),
            ('ref: R1, pad: "3", net: VCC', "harness wire 1: R1 has no pad 3"),
            (
                'ref: R1, pad: "1", net: LED_ANODE',
                "harness wire 1: R1 pad 1 carries VCC on the board, not LED_ANODE",
            ),
            (
                'ref: SW1, pad: "1", net: VCC',
                "harness wire 1: SW1 pad 1 carries VDD_CTRL on the board, not VCC",
            ),
        ],
        ids=["unknown-reference", "unknown-pad", "other-net", "through-hole-other-net"],
    )
    def test_wire_end_that_disagrees_with_the_board_refuses_the_export(
        self, tmp_path, monkeypatch, local_symbol_project, end, fault
    ):
        first = harness_wire(end, 'item: cutout, terminal: "1"')
        # No series path here: with one, moving wire 1 off R1 pad 1 would
        # break the path first, which is the path's own diagnostic.
        self._land(
            local_symbol_project,
            "purchasing:\n" + self.ROWS,
            self._harness(
                wires=(first, self.MIDDLE, self.FROM_RESISTOR, self.EARTH_BOND), series=False
            ),
        )
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "project.kct" in error and "harness wire list cannot be read" in error
        assert fault in error
        assert not out.exists()

    def test_harness_terminal_without_a_wire_list_refuses_the_export(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS)
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "purchasing list cannot be read" in error
        assert (
            "purchasing row 1 (Normally closed manual-reset thermal cutout) terminal '1' is declared "
            "for the harness but no wire ends there" in error
        )
        assert not out.exists()

    def test_invalid_harness_declaration_names_the_wire(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._land(
            local_symbol_project,
            "purchasing:\n" + self.ROWS,
            self._harness(wires=(harness_wire("item: cutout", "chassis: protective-earth"),)),
        )
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert not result.success
        [error] = result.errors
        assert "the harness wire list cannot be read" in error
        assert "harness wire 1 ends.0: a wire end on a purchased part names its terminal" in error
        assert not out.exists()

    def test_invalid_spec_elsewhere_refuses_only_when_a_harness_is_declared(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        broken = "decisions:\n  - topic: unfinished\n"
        self._land(local_symbol_project, broken)
        _, control = self._export(monkeypatch, local_symbol_project, tmp_path / "control")
        assert control.success, control.errors

        self._land(local_symbol_project, broken + "purchasing:\n" + self.ROWS, self._harness())
        _, refused = self._export(monkeypatch, local_symbol_project, tmp_path / "treated")

        assert not refused.success
        [error] = refused.errors
        assert (
            "purchasing list and harness wire list cannot be read" in error and "decisions" in error
        )
        assert not (tmp_path / "treated").exists()

    def test_refused_harness_keeps_the_previous_bundle(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out)
        assert first.success, first.errors
        before = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}

        bypass = harness_wire('item: cutout, terminal: "1"', 'item: cutout, terminal: "2"')
        self._land(
            local_symbol_project,
            "purchasing:\n" + self.ROWS,
            self._harness(
                wires=(self.TO_CUTOUT, self.MIDDLE, self.FROM_RESISTOR, self.EARTH_BOND, bypass)
            ),
        )
        _, refused = self._export(monkeypatch, local_symbol_project, out)

        assert not refused.success and f"shorts cutout in {self.PATH_NAME}" in str(refused.errors)
        assert {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
        assert verify_manifest(out / "manifest.json") == []
        assert self._read_wire_list(out / "harness.json") == self.PER_BOARD

    @pytest.mark.parametrize("project_zip", [False, True], ids=["direct", "published"])
    def test_rerun_without_the_harness_withdraws_the_list(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        out = tmp_path / "bundle"
        _, first = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert first.success, first.errors
        assert (out / "harness.json").is_file()

        self._land(local_symbol_project, "purchasing:\n" + self.PLAIN_ROWS)
        _, second = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )

        assert second.success, second.errors
        assert second.harness_path is None and second.harness_wires == 0
        assert not (out / "harness.json").exists()
        assert "harness.json" not in self._manifest(second)
        assert verify_manifest(second.manifest_path) == []
        assert (out / "purchasing.json").is_file() and (out / "bom_jlcpcb.csv").is_file()

    def test_dry_run_lists_the_wire_list_and_refuses_a_broken_one(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        from kicad_tools.export import assembly

        monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)
        config = ManufacturingConfig(include_report=False)
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        pkg = ManufacturingPackage(
            pcb_path=local_symbol_project, manufacturer="jlcpcb", config=config
        )
        out = tmp_path / "out"

        planned = pkg.export(out, dry_run=True)

        assert planned.success, planned.errors
        assert planned.harness_path == out / "harness.json" and planned.harness_wires == 4
        assert planned.harness_path in planned.all_files
        assert not out.exists()

        self._land(
            local_symbol_project,
            "purchasing:\n" + self.ROWS,
            self._harness(wires=(self.TO_CUTOUT, self.FROM_RESISTOR, self.EARTH_BOND)),
        )
        refused = pkg.export(out, dry_run=True)

        assert not refused.success and "is broken between cutout and resistor" in str(
            refused.errors
        )
        assert not out.exists()

    @pytest.mark.parametrize("project_zip", [False, True])
    @pytest.mark.parametrize("declared", [False, True])
    def test_buyer_file_keeps_its_bytes(
        self, tmp_path, monkeypatch, local_symbol_project, project_zip, declared
    ):
        self._land(
            local_symbol_project,
            "purchasing:\n" + (self.ROWS if declared else self.PLAIN_ROWS),
            self._harness() if declared else "",
        )
        out = tmp_path / "bundle"
        out.mkdir()
        buyer = out / "harness.json"
        buyer.write_bytes(b'{"buyer_note":"retain"}')
        _, result = self._export(
            monkeypatch, local_symbol_project, out, include_project_zip=project_zip
        )
        assert buyer.read_bytes() == b'{"buyer_note":"retain"}'
        if declared:
            assert not result.success and "harness.json" in str(result.errors)
            assert list(out.iterdir()) == [buyer]
        else:
            assert result.success, result.errors
            assert "harness.json" not in self._manifest(result)

    @pytest.mark.parametrize("manifest", [False, True])
    def test_edited_wire_list_keeps_last_bundle(
        self, tmp_path, monkeypatch, local_symbol_project, manifest
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        out = tmp_path / "bundle"
        _, first = self._export(monkeypatch, local_symbol_project, out, include_manifest=manifest)
        assert first.success, first.errors
        path = out / "harness.json"
        data = path.read_text().replace("SYN-THERMO-1", "BUYER-THERMO-1")
        path.write_text(data)
        self._land(local_symbol_project, "purchasing:\n" + self.PLAIN_ROWS)
        _, refused = self._export(monkeypatch, local_symbol_project, out, include_manifest=manifest)
        assert not refused.success and "harness.json" in str(refused.errors)
        assert path.read_text() == data

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("bom_filename", "harness.json"),
            ("pnp_filename", "nested/../harness.json"),
            ("project_zip_name", "harness.json"),
            ("manifest_name", "harness.json"),
            ("manifest_name", "Harness.JSON"),
            ("gerbers_subdir", "harness.json"),
            ("pnp_filename", "harness.json/placement.csv"),
        ],
    )
    def test_harness_path_conflict_is_reported_before_writing(
        self, tmp_path, monkeypatch, local_symbol_project, field, value
    ):
        self._land(local_symbol_project, "purchasing:\n" + self.ROWS, self._harness())
        out = tmp_path / "bundle"
        _, result = self._export(monkeypatch, local_symbol_project, out, **{field: value})
        assert not result.success
        assert "harness.json" in str(result.errors) and field in str(result.errors)
        assert not out.exists()

    def test_mapped_terminals_and_harness_wires_coexist(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """A part may land one terminal on the board and wire another by the harness."""
        # The receptacle: terminal 1 lands on SW1 pad 1, terminal 2 is wired to
        # the resistor's lug by the harness, terminal 3 is unused.
        receptacle = (
            "  - id: receptacle\n"
            "    description: Panel receptacle\n"
            "    quantity: 1\n"
            "    refs: [SW1]\n"
            "    manufacturer: Example Connector Co\n"
            "    mpn: SYN-RECEPT-1\n"
            "    terminals:\n"
            '      - {terminal: "1", ref: SW1, pad: "1", net: VDD_CTRL}\n'
            '      - {terminal: "2", harness: true}\n'
            '      - {terminal: "3", unused: true}\n'
        )
        rows = self.CUTOUT_ROW + self.RESISTOR_ROW + self.HEATSINK_ROW + receptacle
        tap = harness_wire('item: resistor, terminal: "2"', 'item: receptacle, terminal: "2"')
        # The resistor's other lug goes to the receptacle; R1.2 is not wired.
        harness = self._harness(
            wires=(self.TO_CUTOUT, self.MIDDLE, tap, self.EARTH_BOND), series=False
        )
        self._land(local_symbol_project, "purchasing:\n" + rows, harness)
        out = tmp_path / "out"
        _, result = self._export(monkeypatch, local_symbol_project, out)

        assert result.success, result.errors
        items = TestPurchasingList._read_exported_list(result.purchasing_path)["items"]
        assert items[3]["terminals"] == [
            {"terminal": "1", "ref": "SW1", "pad": "1", "net": "VDD_CTRL"},
            {"terminal": "3", "unused": True},
        ]
        wire_list = self._read_wire_list(result.harness_path)
        assert wire_list["wires"][2]["ends"][1] == {
            "kind": "purchased",
            "item": "receptacle",
            "terminal": "2",
        }
        # Parts follow the purchasing rows' order: the receptacle is the fourth.
        assert wire_list["parts"][3] == {
            "item": "receptacle",
            "description": "Panel receptacle",
            "per_board": 1,
            "refs": ["SW1"],
            "status": "selected",
            "manufacturer": "Example Connector Co",
            "mpn": "SYN-RECEPT-1",
            "terminals": ["2"],
        }
        assert "series" not in wire_list

        # The landed terminal keeps its board check: a wrong net still refuses.
        self._land(
            local_symbol_project,
            "purchasing:\n" + rows.replace("net: VDD_CTRL}", "net: VCC}"),
            harness,
        )
        _, refused = self._export(monkeypatch, local_symbol_project, tmp_path / "refused")
        assert not refused.success
        [error] = refused.errors
        assert "purchasing list cannot be read" in error
        assert (
            "purchasing row 4 (Panel receptacle) terminal '1': SW1 pad 1 carries VDD_CTRL "
            "on the board, not VCC" in error
        )
        assert not (tmp_path / "refused").exists()

    def test_only_a_harness_with_board_ends_reads_the_board(
        self, tmp_path, monkeypatch, local_symbol_project
    ):
        """A harness with no board end adds no board read; one with a board end reads it once."""
        from kicad_tools.exceptions import ParseError
        from kicad_tools.schema.pcb import PCB

        reads = []
        load = PCB.load
        monkeypatch.setattr(
            PCB, "load", lambda path: (reads.append(Path(path).name), load(path))[1]
        )
        local_symbol_project.write_text(HARNESS_LAND)

        def export(label, purchasing, harness):
            self._write_spec(local_symbol_project, purchasing, harness)
            before = len(reads)
            _, result = self._export(monkeypatch, local_symbol_project, tmp_path / label)
            assert result.success, result.errors
            return reads[before:]

        # Off the board alone: every harness terminal is reached by a wire
        # between two purchased parts or a chassis point.
        off_board_rows = (
            "  - id: cutout\n    description: Cutout\n    quantity: 1\n"
            "    manufacturer: Example\n    mpn: SYN-T\n"
            '    terminals:\n      - {terminal: "2", harness: true}\n'
            "  - id: resistor\n    description: Resistor\n    quantity: 1\n"
            "    manufacturer: Example\n    mpn: SYN-R\n"
            '    terminals:\n      - {terminal: "1", harness: true}\n'
            "  - id: heatsink\n    description: Heatsink\n    quantity: 1\n"
            "    manufacturer: Example\n    mpn: SYN-HS\n"
            "    terminals:\n      - {terminal: earth, harness: true}\n"
        )
        lug_to_lug = harness_wire('item: cutout, terminal: "2"', 'item: resistor, terminal: "1"')
        earth = harness_wire("item: heatsink, terminal: earth", "chassis: protective-earth")
        plain = export("plain", "purchasing:\n" + self.PLAIN_ROWS, "")
        no_board = export(
            "off-board",
            "purchasing:\n" + off_board_rows,
            self._harness(wires=(lug_to_lug, earth), series=False),
        )
        on_board = export("on-board", "purchasing:\n" + self.ROWS, self._harness())

        assert len(no_board) == len(plain)
        assert len(on_board) == len(plain) + 1

        def unreadable(path):
            raise ParseError("Unexpected end of input")

        monkeypatch.setattr(PCB, "load", unreadable)
        _, refused = self._export(monkeypatch, local_symbol_project, tmp_path / "refused")

        assert not refused.success
        [error] = refused.errors
        assert "harness wire list" in error and "board.kicad_pcb" in error
        assert not (tmp_path / "refused").exists()

    @pytest.mark.skipif(find_kicad_cli() is None, reason="Native KiCad CLI is not installed")
    def test_real_assembly_output_is_untouched_by_harness_wires(self, tmp_path):
        """The real BOM/CPL pipeline sees no harness wire; the real board still checks its ends."""
        design = tmp_path / "board" / "output"
        shutil.copytree(Path(__file__).parent / "fixtures" / "project_archive_10108", design)
        spec = design.parent / "project.kct"
        # R1.1 is on VCC and R1.2 on GND on this board.
        plain_rows = (
            "purchasing:\n"
            "  - description: Normally closed thermal cutout\n"
            "    quantity: 1\n    manufacturer: Example\n    mpn: SYN-THERMO-1\n"
            "  - description: Chassis resistor\n"
            "    quantity: 1\n    manufacturer: Example\n    mpn: SYN-CHASSIS-R-1\n"
        )
        rows = (
            "purchasing:\n"
            "  - id: cutout\n"
            "    description: Normally closed thermal cutout\n"
            "    quantity: 1\n    manufacturer: Example\n    mpn: SYN-THERMO-1\n"
            '    terminals:\n      - {terminal: "1", harness: true}\n      - {terminal: "2", harness: true}\n'
            "  - id: resistor\n"
            "    description: Chassis resistor\n"
            "    quantity: 1\n    manufacturer: Example\n    mpn: SYN-CHASSIS-R-1\n"
            '    terminals:\n      - {terminal: "1", harness: true}\n      - {terminal: "2", harness: true}\n'
        )
        to_cutout = harness_wire('ref: R1, pad: "1", net: VCC', 'item: cutout, terminal: "1"')
        middle = harness_wire('item: cutout, terminal: "2"', 'item: resistor, terminal: "1"')
        from_resistor = harness_wire('item: resistor, terminal: "2"', 'ref: R1, pad: "2", net: GND')
        harness = "harness:\n  wires:\n" + to_cutout + middle + from_resistor
        harness += (
            "  series:\n    - name: Fused line\n      path:\n"
            '        - {ref: R1, pad: "1"}\n        - {item: cutout}\n        - {item: resistor}\n'
            '        - {ref: R1, pad: "2"}\n'
        )

        def export(label, purchasing):
            spec.write_text("kct_version: '1.0'\nproject:\n  name: t\n" + purchasing)
            config = ManufacturingConfig(
                output_dir=tmp_path / label,
                include_gerbers=False,
                include_report=False,
                silk_fix=False,
                emit_drc_constraints=False,
                auto_lcsc=False,
                preflight=PreflightConfig(skip_all=True),
            )
            return ManufacturingPackage(
                design / "board_v07.kicad_pcb", design / "board.kicad_sch", config=config
            ).export()

        control = export("control", plain_rows)
        wired = export("wired", rows + harness)
        assert control.success and wired.success, (control.errors, wired.errors)

        for name in ("bom_jlcpcb.csv", "cpl_jlcpcb.csv"):
            assert (tmp_path / "wired" / name).read_bytes() == (
                tmp_path / "control" / name
            ).read_bytes()
        rows_out = list(
            csv.reader(io.StringIO(wired.assembly_result.pnp_path.read_text("utf-8-sig")))
        )
        assert [row[0] for row in rows_out[1:]] == ["R1", "R2"]
        assert verify_manifest(wired.manifest_path) == []
        assert self._read_wire_list(wired.harness_path)["wires"][1]["ends"] == [
            {"kind": "purchased", "item": "cutout", "terminal": "2"},
            {"kind": "purchased", "item": "resistor", "terminal": "1"},
        ]
        assert control.harness_path is None and not (tmp_path / "control" / "harness.json").exists()

        refused = export("refused", rows + harness.replace("net: VCC", "net: GND", 1))
        assert not refused.success
        assert "harness wire 1: R1 pad 1 carries VCC on the board, not GND" in str(refused.errors)
        assert not (tmp_path / "refused").exists()


class TestSimulationEvidence:
    """Issue #10468: revision-bound simulation limits and fault-case evidence."""

    DECK = b"* fault: gate open, command on\nV1 in 0 SIN(0 325 50)\n.end\n"

    @staticmethod
    def _digest(data: bytes) -> str:
        import hashlib

        return hashlib.sha256(data).hexdigest()

    def _project(self, tmp_path, monkeypatch, cases=None):
        project = tmp_path / "project"
        (project / "sim").mkdir(parents=True)
        pcb = project / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project / "board.kicad_pro").write_text("{}")
        for name, value in (("installed", 85.6), ("proposed", 121.5)):
            (project / "sim" / f"{name}.cir").write_bytes(self.DECK + name.encode())
            self._write_result(project, name, value)
        declared = cases or [self._case("installed"), self._case("proposed")]
        (project / "board.simulations.json").write_text(json.dumps({"cases": declared}))

        from kicad_tools.export import assembly

        def fake_assembly_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom = od / "bom_jlcpcb.csv"
            bom.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_assembly_export)
        return project, pcb

    @staticmethod
    def _case(name, **extra):
        case = {
            "name": name,
            "deck": f"sim/{name}.cir",
            "result": f"sim/{name}.result.json",
            "quantity": "optotriac_irms",
            "unit": "mA",
            "upper": 100,
        }
        case.update(extra)
        return case

    def _write_result(self, project, name, measured, **override):
        record = {
            "case": name,
            "quantity": "optotriac_irms",
            "unit": "mA",
            "value": measured,
            "deck_sha256": self._digest((project / "sim" / f"{name}.cir").read_bytes()),
        }
        record.update(override)
        (project / "sim" / f"{name}.result.json").write_text(json.dumps(record))

    @staticmethod
    def _export(pcb, tmp_path, name="bundle"):
        config = ManufacturingConfig(
            include_report=False, bom_source="pcb", preflight=PreflightConfig(skip_all=True)
        )
        result = ManufacturingPackage(pcb_path=pcb, config=config).export(tmp_path / name)
        assert result.success, result.errors
        return result

    @staticmethod
    def _cases(result):
        return {c["name"]: c for c in result.simulation["cases"]}

    def test_pass_and_out_of_range_reported_in_readme_and_manifest(self, tmp_path, monkeypatch):
        _, pcb = self._project(tmp_path, monkeypatch)
        result = self._export(pcb, tmp_path)
        cases = self._cases(result)
        assert cases["installed"]["status"] == "pass"
        assert cases["installed"]["measured"] == 85.6
        assert cases["proposed"]["status"] == "out_of_range"
        assert (cases["proposed"]["measured"], cases["proposed"]["upper"]) == (121.5, 100.0)
        assert cases["proposed"]["unit"] == "mA"

        manifest = json.loads(result.manifest_path.read_text())
        assert {c["name"]: c["status"] for c in manifest["simulation"]["cases"]} == {
            "installed": "pass",
            "proposed": "out_of_range",
        }
        assert "simulation" not in {pr["name"] for pr in manifest.get("preflight", [])}
        readme = result.readme_path.read_text()
        assert "[PASS] installed: optotriac_irms = 85.6 mA (limit <= 100 mA)" in readme
        assert "[OUT OF RANGE] proposed: optotriac_irms = 121.5 mA (limit <= 100 mA)" in readme
        assert "Native DRC:" in readme
        assert any("proposed" in w for w in result.warnings)

    def test_bundle_verifies_after_move_and_detects_modified_evidence(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        result = self._export(pcb, tmp_path)
        manifest = json.loads(result.manifest_path.read_text())
        case = next(c for c in manifest["simulation"]["cases"] if c["name"] == "installed")
        assert case["tested_sha256"] == case["current_sha256"]
        for rel in case["evidence"]:
            assert rel in manifest["files"]

        moved = tmp_path / "recipient"
        shutil.copytree(result.output_dir, moved)
        shutil.rmtree(project)
        shutil.rmtree(result.output_dir)
        assert verify_manifest(moved / "manifest.json") == []
        packaged = moved / "simulation" / "proposed" / "sim" / "proposed.result.json"
        packaged.write_text(packaged.read_text().replace("121.5", "90"))
        assert any("sha256 mismatch" in e for e in verify_manifest(moved / "manifest.json"))

    def test_edited_deck_with_retained_result_is_stale(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "sim" / "installed.cir").write_bytes(self.DECK + b"changed")
        cases = self._cases(self._export(pcb, tmp_path))
        assert cases["installed"]["status"] == "stale"
        assert cases["installed"]["tested_sha256"] != cases["installed"]["current_sha256"]
        assert cases["proposed"]["status"] == "out_of_range"

    def test_omitted_library_recorded_by_producer_invalidates_case(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        model = project / "sim" / "supply.lib"
        model.write_text("Rsource in out 10")
        digest = self._digest(model.read_bytes())
        self._write_result(
            project,
            "installed",
            85.6,
            inputs={"sim/supply.lib": digest, "sim/absent_from_disk.lib": digest},
        )
        model.write_text("Rsource in out 25")
        result = self._export(pcb, tmp_path)
        manifest = json.loads(result.manifest_path.read_text())
        case = next(c for c in manifest["simulation"]["cases"] if c["name"] == "installed")
        assert case["status"] == "invalid"
        assert "sim/supply.lib" in case["diagnostic"]
        assert "sim/absent_from_disk.lib" in case["diagnostic"]
        for name in ("supply.lib", "absent_from_disk.lib"):
            assert not any(rel.endswith(name) for rel in case["evidence"])
            assert not any(rel.endswith(name) for rel in manifest["files"])

    @pytest.mark.parametrize(
        "producer_only",
        [[], ["sim/retired-a.lib", "sim/retired-b.lib"]],
        ids=["missing", "invalid"],
    )
    def test_missing_model_with_readable_result(self, tmp_path, monkeypatch, producer_only):
        declared = "sim/supply.lib"
        case = self._case("installed", inputs=[declared])
        project, pcb = self._project(tmp_path, monkeypatch, [case])
        recorded = dict.fromkeys([declared, *producer_only], self._digest(b"tested model"))
        self._write_result(project, "installed", 85.6, inputs=recorded)

        result = self._export(pcb, tmp_path)
        manifest = json.loads(result.manifest_path.read_text())
        row = manifest["simulation"]["cases"][0]
        if producer_only:
            assert row["status"] == "invalid"
            assert all(path in row["diagnostic"] for path in producer_only)
        else:
            assert row["status"] == "missing"
            assert declared in row["diagnostic"]
        assert row["diagnostic"] in result.readme_path.read_text()
        assert not any(path.endswith(".lib") for path in row["evidence"])
        assert not any(path.endswith(".lib") for path in manifest["files"])

    def test_removed_result_is_missing(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "sim" / "installed.result.json").unlink()
        cases = self._cases(self._export(pcb, tmp_path))
        assert cases["installed"]["status"] == "missing"

    @pytest.mark.parametrize(
        "override",
        [
            {"case": "other"},
            {"unit": "A"},
            {"quantity": "heat"},
            {"value": "85.6"},
            {"value": True},
            {"value": None},
            {"deck_sha256": "nothex"},
        ],
    )
    def test_mismatched_or_malformed_record_cannot_pass(self, tmp_path, monkeypatch, override):
        project, pcb = self._project(tmp_path, monkeypatch)
        self._write_result(project, "installed", 85.6, **override)
        case = self._cases(self._export(pcb, tmp_path))["installed"]
        assert case["status"] == "invalid"
        assert case["diagnostic"]

    @pytest.mark.parametrize("raw", ["NaN", "Infinity", "{not json", "[1]"])
    def test_non_finite_or_unparseable_result_is_invalid(self, tmp_path, monkeypatch, raw):
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "sim" / "installed.result.json").write_text(
            raw
            if raw.startswith(("{", "["))
            else '{"case": "installed", "quantity": "optotriac_irms", "unit": "mA", "value": '
            + raw
            + "}"
        )
        assert self._cases(self._export(pcb, tmp_path))["installed"]["status"] == "invalid"

    def test_bounds_are_inclusive_and_lower_bound_applies(self, tmp_path, monkeypatch):
        cases = [
            self._case("installed"),
            self._case("proposed", upper=None, lower=130),
        ]
        for case in cases:
            case.pop("upper") if case["upper"] is None else None
        project, pcb = self._project(tmp_path, monkeypatch, cases)
        self._write_result(project, "installed", 100.0)
        got = self._cases(self._export(pcb, tmp_path))
        assert got["installed"]["status"] == "pass"
        assert got["proposed"]["status"] == "out_of_range"  # 121.5 < lower 130

    @pytest.mark.parametrize("ref", ["../outside.cir", "/etc/hostname", "sim/../../x"])
    def test_reference_outside_project_root_is_invalid(self, tmp_path, monkeypatch, ref):
        cases = [self._case("installed", deck=ref)]
        _, pcb = self._project(tmp_path, monkeypatch, cases)
        case = self._cases(self._export(pcb, tmp_path))["installed"]
        assert case["status"] == "invalid"
        assert "outside the project root" in case["diagnostic"]

    def test_symlink_escaping_project_root_is_invalid(self, tmp_path, monkeypatch):
        outside = tmp_path / "secret.cir"
        outside.write_text("secret")
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "sim" / "installed.cir").unlink()
        (project / "sim" / "installed.cir").symlink_to(outside)
        case = self._cases(self._export(pcb, tmp_path))["installed"]
        assert case["status"] == "invalid"
        assert not list((tmp_path / "bundle").rglob("secret*"))

    def test_extra_declared_input_binds_the_result(self, tmp_path, monkeypatch):
        cases = [self._case("installed", inputs=["sim/model.lib"])]
        project, pcb = self._project(tmp_path, monkeypatch, cases)
        lib = project / "sim" / "model.lib"
        lib.write_text("v1")
        self._write_result(
            project, "installed", 85.6, inputs={"sim/model.lib": self._digest(b"v1")}
        )
        assert self._cases(self._export(pcb, tmp_path))["installed"]["status"] == "pass"
        lib.write_text("v2")
        assert self._cases(self._export(pcb, tmp_path, "b2"))["installed"]["status"] == "stale"

    def test_malformed_declaration_is_diagnosed_not_fatal(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "board.simulations.json").write_text("{nope")
        result = self._export(pcb, tmp_path)
        assert result.simulation["cases"] == []
        assert "diagnostic" in result.simulation
        assert any("Simulation evidence" in w for w in result.warnings)

    def test_no_declaration_keeps_existing_output(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "board.simulations.json").unlink()
        result = self._export(pcb, tmp_path)
        assert result.simulation is None
        assert "simulation" not in json.loads(result.manifest_path.read_text())
        assert "Simulation evidence" not in result.readme_path.read_text()
        assert not (result.output_dir / "simulation").exists()

    @pytest.mark.parametrize("include_project_zip", [True, False])
    def test_reexport_without_declaration_removes_old_evidence(
        self, tmp_path, monkeypatch, include_project_zip
    ):
        project, pcb = self._project(tmp_path, monkeypatch)
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=include_project_zip,
            bom_source="pcb",
            preflight=PreflightConfig(skip_all=True),
        )
        bundle = tmp_path / "bundle"
        result = ManufacturingPackage(pcb_path=pcb, config=config).export(bundle)
        assert result.success, result.errors
        assert (result.output_dir / "simulation").is_dir()
        (project / "board.simulations.json").unlink()
        result = ManufacturingPackage(pcb_path=pcb, config=config).export(bundle)
        assert result.success, result.errors
        assert not (result.output_dir / "simulation").exists()

    @pytest.mark.parametrize("include_project_zip", [True, False])
    def test_export_into_project_dir_preserves_authored_simulation_files(
        self, tmp_path, monkeypatch, include_project_zip
    ):
        project, pcb = self._project(tmp_path, monkeypatch)
        (project / "board.simulations.json").unlink()
        authored = project / "simulation" / "input.cir"
        authored.parent.mkdir(parents=True)
        authored.write_bytes(b"* user-authored simulation deck\n.end\n")

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=include_project_zip,
            bom_source="pcb",
            preflight=PreflightConfig(skip_all=True),
        )
        result = ManufacturingPackage(pcb_path=pcb, config=config).export(project)
        assert result.success, result.errors
        assert authored.is_file()
        assert authored.read_bytes() == b"* user-authored simulation deck\n.end\n"

    @pytest.mark.parametrize("include_project_zip", [True, False])
    def test_reexport_into_project_dir_cleans_only_generated_evidence(
        self, tmp_path, monkeypatch, include_project_zip
    ):
        project, pcb = self._project(tmp_path, monkeypatch)
        authored = project / "simulation" / "input.cir"
        authored.parent.mkdir(parents=True)
        authored.write_bytes(b"* keep me\n")

        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=include_project_zip,
            bom_source="pcb",
            preflight=PreflightConfig(skip_all=True),
        )
        first = ManufacturingPackage(pcb_path=pcb, config=config).export(project)
        assert first.success, first.errors
        assert authored.read_bytes() == b"* keep me\n"
        assert (project / "simulation" / "declaration.json").is_file()
        assert (project / "simulation" / "installed" / "sim" / "installed.cir").is_file()

        (project / "board.simulations.json").unlink()
        second = ManufacturingPackage(pcb_path=pcb, config=config).export(project)
        assert second.success, second.errors
        assert authored.is_file()
        assert authored.read_bytes() == b"* keep me\n"
        assert not (project / "simulation" / "declaration.json").exists()
        assert not (project / "simulation" / "installed").exists()

    @pytest.mark.parametrize("include_project_zip", [True, False])
    @pytest.mark.parametrize(
        "destination", ["simulation/declaration.json", "simulation/installed/sim/installed.cir"]
    )
    def test_rejects_existing_simulation_evidence_destinations(
        self, tmp_path, monkeypatch, include_project_zip, destination
    ):
        project, pcb = self._project(tmp_path, monkeypatch)
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=include_project_zip,
            bom_source="pcb",
            preflight=PreflightConfig(skip_all=True),
        )
        authored = project / destination
        authored.parent.mkdir(parents=True)
        authored.write_bytes(b"authored evidence\n")
        result = ManufacturingPackage(pcb_path=pcb, config=config).export(project)

        assert not result.success
        assert any(str(Path(destination)) in error for error in result.errors)
        assert authored.read_bytes() == b"authored evidence\n"
        assert not (project / config.manifest_name).exists()
        assert not (project / "bom_jlcpcb.csv").exists()

    @pytest.mark.parametrize("include_project_zip", [True, False])
    @pytest.mark.parametrize("edit_during_export", [False, True])
    def test_reexport_preserves_edited_simulation_evidence(
        self, tmp_path, monkeypatch, include_project_zip, edit_during_export
    ):
        from kicad_tools.export.manufacturing import _PackageOutputs

        project, pcb = self._project(tmp_path, monkeypatch)
        config = ManufacturingConfig(
            include_report=False,
            include_project_zip=include_project_zip,
            bom_source="pcb",
            preflight=PreflightConfig(skip_all=True),
        )
        package = ManufacturingPackage(pcb_path=pcb, config=config)
        first = package.export(project)
        assert first.success, first.errors
        manifest = first.manifest_path.read_bytes()
        declaration = project / "simulation/declaration.json"
        if edit_during_export:
            seed = _PackageOutputs.seed

            def edit_before_seed(layout, candidate):
                declaration.write_bytes(b"edited after export\n")
                return seed(layout, candidate)

            monkeypatch.setattr(_PackageOutputs, "seed", edit_before_seed)
        else:
            declaration.write_bytes(b"edited after export\n")

        second = package.export(project)
        assert not second.success
        assert any(str(Path("simulation/declaration.json")) in error for error in second.errors)
        assert declaration.read_bytes() == b"edited after export\n"
        assert first.manifest_path.read_bytes() == manifest

    def test_readme_reserves_native_drc_for_kicad_reports(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)

        # 1. kct-check report (e.g. `kct check --drc-only --only zero_length_segment`)
        kct_report = project / "kct_drc.json"
        kct_report.write_text(
            json.dumps(
                {
                    "file": pcb.name,
                    "manufacturer": "jlcpcb",
                    "layers": 2,
                    "summary": {
                        "errors": 0,
                        "warnings": 0,
                        "rules_checked": 1,
                        "rules_skipped": 56,
                        "passed": True,
                    },
                    "violations": [],
                }
            )
        )
        kct_cfg = ManufacturingConfig(
            include_report=False,
            bom_source="pcb",
            preflight=PreflightConfig(skip_erc=True, drc_report_path=kct_report),
        )
        kct_result = ManufacturingPackage(pcb_path=pcb, config=kct_cfg).export(tmp_path / "b_kct")
        assert kct_result.success, kct_result.errors
        kct_drc_pr = next(pr for pr in kct_result.preflight_results if pr.name == "drc")
        assert kct_drc_pr.drc_report_source == "kct-check"
        kct_readme = kct_result.readme_path.read_text()
        assert "Native DRC: OK" not in kct_readme
        assert (
            "Native DRC: not provided (preflight read a kct-check report, not kicad-cli)"
            in kct_readme
        )
        assert "Preflight DRC (kct-check): OK (DRC: 0 errors, 0 warnings)" in kct_readme

        # 2. kicad-cli JSON report with 2 warnings
        kicad_report = project / "kicad_drc.json"
        kicad_report.write_text(
            json.dumps(
                {
                    "source": pcb.name,
                    "date": "2026-11-28T00:00:00+00:00",
                    "violations": [
                        {
                            "type": "silk_over_copper",
                            "description": "Silkscreen clipped by solder mask",
                            "severity": "warning",
                            "items": [],
                        },
                        {
                            "type": "silk_over_copper",
                            "description": "Silkscreen overlap",
                            "severity": "warning",
                            "items": [],
                        },
                    ],
                    "unconnected_items": [],
                    "schematic_parity": [],
                }
            )
        )
        kicad_cfg = ManufacturingConfig(
            include_report=False,
            bom_source="pcb",
            preflight=PreflightConfig(skip_erc=True, drc_report_path=kicad_report),
        )
        kicad_result = ManufacturingPackage(pcb_path=pcb, config=kicad_cfg).export(
            tmp_path / "b_kicad"
        )
        assert kicad_result.success, kicad_result.errors
        kicad_drc_pr = next(pr for pr in kicad_result.preflight_results if pr.name == "drc")
        assert kicad_drc_pr.drc_report_source == "kicad-cli"
        kicad_readme = kicad_result.readme_path.read_text()
        assert "Native DRC: WARN (DRC passed with 2 warning(s))" in kicad_readme

        # 3. kicad-cli text report (.rpt)
        kicad_rpt = project / "kicad_drc.rpt"
        kicad_rpt.write_text(
            f"** Drc report for {pcb.name} **\n"
            "** Created on 2026-11-28T00:00:00+0000 **\n\n"
            "** Found 0 DRC violations **\n"
            "** Found 0 Footprint errors **\n"
            "** End of Report **\n"
        )
        rpt_cfg = ManufacturingConfig(
            include_report=False,
            bom_source="pcb",
            preflight=PreflightConfig(skip_erc=True, drc_report_path=kicad_rpt),
        )
        rpt_result = ManufacturingPackage(pcb_path=pcb, config=rpt_cfg).export(tmp_path / "b_rpt")
        assert rpt_result.success, rpt_result.errors
        rpt_drc_pr = next(pr for pr in rpt_result.preflight_results if pr.name == "drc")
        assert rpt_drc_pr.drc_report_source == "kicad-cli"
        assert "Native DRC: OK (DRC: 0 errors, 0 warnings)" in rpt_result.readme_path.read_text()

        for result in (kct_result, kicad_result, rpt_result):
            manifest = json.loads(result.manifest_path.read_text())
            drc = next(check for check in manifest["preflight"] if check["name"] == "drc")
            assert set(drc) == {"name", "status", "message"}

    @pytest.mark.parametrize("deck_alias", ["sim/installed.cir", "./sim/installed.cir"])
    def test_deck_repeated_in_inputs_is_rejected_even_with_replacement_digest(
        self, tmp_path, monkeypatch, deck_alias
    ):
        cases = [self._case("installed", inputs=[deck_alias])]
        project, pcb = self._project(tmp_path, monkeypatch, cases)
        current_digest = self._digest((project / "sim" / "installed.cir").read_bytes())
        stale_digest = "0" * 64
        self._write_result(
            project,
            "installed",
            85.6,
            deck_sha256=stale_digest,
            inputs={"sim/installed.cir": current_digest},
        )
        case = self._cases(self._export(pcb, tmp_path))["installed"]
        assert case["status"] == "invalid"
        assert "deck" in case["diagnostic"]
        assert "tested_sha256" not in case

    def test_duplicate_inputs_in_declaration_is_invalid(self, tmp_path, monkeypatch):
        cases = [self._case("installed", inputs=["sim/model.lib", "./sim/model.lib"])]
        project, pcb = self._project(tmp_path, monkeypatch, cases)
        (project / "sim" / "model.lib").write_text("v1")
        self._write_result(
            project, "installed", 85.6, inputs={"sim/model.lib": self._digest(b"v1")}
        )
        case = self._cases(self._export(pcb, tmp_path))["installed"]
        assert case["status"] == "invalid"
        assert "more than once" in case["diagnostic"]

    @pytest.mark.parametrize("secret_content", ["TOP_SECRET_NOT_JSON", '{"cases": []}'])
    def test_declaration_symlink_escaping_project_root_is_rejected_without_reading(
        self, tmp_path, monkeypatch, secret_content
    ):
        outside = tmp_path / "outside_secret.txt"
        outside.write_text(secret_content)
        project, pcb = self._project(tmp_path, monkeypatch)
        decl = project / "board.simulations.json"
        decl.unlink()
        decl.symlink_to(outside)

        result = self._export(pcb, tmp_path)
        assert result.simulation["declaration"] is None
        assert result.simulation["cases"] == []
        assert "outside the project root" in result.simulation["diagnostic"]
        assert not (result.output_dir / "simulation").exists()
        for f in result.all_files:
            assert secret_content not in f.read_text(errors="ignore")

    def test_dangling_declaration_symlink_outside_project_root_is_rejected(
        self, tmp_path, monkeypatch
    ):
        project, pcb = self._project(tmp_path, monkeypatch)
        decl = project / "board.simulations.json"
        decl.unlink()
        decl.symlink_to(tmp_path / "nonexistent_outside.json")

        result = self._export(pcb, tmp_path)
        assert result.simulation["declaration"] is None
        assert result.simulation["cases"] == []
        assert "outside the project root" in result.simulation["diagnostic"]
        assert not (result.output_dir / "simulation").exists()

    @pytest.mark.parametrize("huge", [10**310, -(10**310)])
    @pytest.mark.parametrize("field_name", ["upper", "lower", "value"])
    def test_overflowing_numeric_values_mark_only_that_case_invalid(
        self, tmp_path, monkeypatch, huge, field_name
    ):
        installed = self._case("installed")
        if field_name in ("upper", "lower"):
            installed[field_name] = huge
        cases = [installed, self._case("proposed")]
        project, pcb = self._project(tmp_path, monkeypatch, cases)
        if field_name == "value":
            self._write_result(project, "installed", huge)

        got = self._cases(self._export(pcb, tmp_path))
        assert got["installed"]["status"] == "invalid"
        assert "finite" in got["installed"]["diagnostic"]
        assert got["proposed"]["status"] == "out_of_range"

    # Issue #10539: packaging failures never fail the export.
    def test_case_named_declaration_json_is_invalid_not_fatal(self, tmp_path, monkeypatch):
        reserved = "declaration.json"
        cases = [self._case(reserved), self._case("installed")]
        project, pcb = self._project(tmp_path, monkeypatch, cases)
        (project / "sim" / f"{reserved}.cir").write_bytes(self.DECK)
        self._write_result(project, reserved, 85.6)

        result = self._export(pcb, tmp_path)
        got = self._cases(result)
        assert got[reserved]["status"] == "invalid"
        assert "declaration.json" in got[reserved]["diagnostic"]
        assert "reserved" in got[reserved]["diagnostic"]
        assert got[reserved]["evidence"] == []
        assert got["installed"]["status"] == "pass"
        assert any("[INVALID] declaration.json" in w for w in result.warnings)

        packaged = result.output_dir / "simulation" / "declaration.json"
        assert packaged.read_bytes() == (project / "board.simulations.json").read_bytes()
        assert not (result.output_dir / "simulation" / reserved / "sim").exists()
        assert verify_manifest(result.manifest_path) == []

    @staticmethod
    def _bundle_files(result):
        return {
            p.relative_to(result.output_dir).as_posix()
            for p in (result.output_dir / "simulation").rglob("*")
            if p.is_file()
        }

    @pytest.mark.parametrize("refresh", [False, True], ids=["fresh", "refresh"])
    @pytest.mark.parametrize("failure", ["opening", "writing"])
    def test_evidence_write_failure_warns_and_manifest_matches_disk(
        self, tmp_path, monkeypatch, refresh, failure
    ):
        project, pcb = self._project(tmp_path, monkeypatch)
        failed = "simulation/installed/sim/installed.cir"
        deck = project / "sim" / "installed.cir"
        if refresh:
            previous = self._export(pcb, tmp_path)
            assert verify_manifest(previous.manifest_path) == []
            assert (previous.output_dir / failed).read_bytes() == deck.read_bytes()
            deck.write_bytes(deck.read_bytes() + b"\n* revised deck\n")
            self._write_result(project, "installed", 85.6)
        real_open = Path.open

        def fail_deck(path, mode="r", *args, **kwargs):
            if mode != "wb" or not path.match(failed):
                return real_open(path, mode, *args, **kwargs)
            if failure == "opening":
                raise OSError(errno.ENAMETOOLONG, "File name too long")
            stream = real_open(path, mode, *args, **kwargs)
            write = stream.write

            def write_prefix(data):
                write(data[:7])
                raise OSError(errno.EFBIG, "File too large")

            stream.write = write_prefix
            return stream

        monkeypatch.setattr(Path, "open", fail_deck)
        result = self._export(pcb, tmp_path)

        assert result.errors == []
        [warning] = [w for w in result.warnings if failed in w]
        assert ("File name too long" if failure == "opening" else "File too large") in warning
        written = {
            "simulation/declaration.json",
            "simulation/installed/sim/installed.result.json",
            "simulation/proposed/sim/proposed.cir",
            "simulation/proposed/sim/proposed.result.json",
        }
        assert self._bundle_files(result) == written
        assert {p.relative_to(result.output_dir).as_posix() for p in result.simulation_paths} == (
            written
        )
        manifest = json.loads(result.manifest_path.read_text())
        assert {rel for rel in manifest["files"] if rel.startswith("simulation/")} == written
        cases = {c["name"]: c for c in manifest["simulation"]["cases"]}
        assert cases["installed"]["status"] == "pass"
        assert cases["installed"]["evidence"] == ["simulation/installed/sim/installed.result.json"]
        assert cases["proposed"]["evidence"] == [
            "simulation/proposed/sim/proposed.cir",
            "simulation/proposed/sim/proposed.result.json",
        ]
        assert verify_manifest(result.manifest_path) == []

        # The partial bundle is owned by its manifest, so a re-export completes it.
        monkeypatch.setattr(Path, "open", real_open)
        again = self._export(pcb, tmp_path)
        assert again.errors == []
        assert (again.output_dir / failed).read_bytes() == deck.read_bytes()
        cases = {c["name"]: c for c in again.simulation["cases"]}
        assert cases["installed"]["evidence"] == [
            failed,
            "simulation/installed/sim/installed.result.json",
        ]
        assert verify_manifest(again.manifest_path) == []

    def test_no_evidence_packaged_reports_verdicts_without_evidence(self, tmp_path, monkeypatch):
        project, pcb = self._project(tmp_path, monkeypatch)
        real_open = Path.open

        def fail_simulation_writes(path, mode="r", *args, **kwargs):
            if mode == "wb" and "simulation" in path.parts:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", fail_simulation_writes)
        result = self._export(pcb, tmp_path)

        assert result.errors == []
        assert len([w for w in result.warnings if "not packaged" in w]) == 5
        assert self._bundle_files(result) == set()
        assert result.simulation_paths == []
        manifest = json.loads(result.manifest_path.read_text())
        assert not any(rel.startswith("simulation/") for rel in manifest["files"])
        assert manifest["simulation"]["declaration"] is None
        assert {c["name"]: c["status"] for c in manifest["simulation"]["cases"]} == {
            "installed": "pass",
            "proposed": "out_of_range",
        }
        assert all(c["evidence"] == [] for c in manifest["simulation"]["cases"])
        readme = result.readme_path.read_text()
        assert "[PASS] installed" in readme
        assert "Evidence files:" not in readme
        assert verify_manifest(result.manifest_path) == []
