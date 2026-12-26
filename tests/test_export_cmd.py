"""Tests for the kct export CLI command."""

import json
from pathlib import Path

import pytest

from kicad_tools.cli import main as kct_main
from kicad_tools.cli.export_cmd import _find_pcb_for_export
from kicad_tools.cli.export_cmd import main as export_main
from kicad_tools.export.pad_pair_gap import PadPair


class TestExportCmdParsing:
    """Tests for CLI argument parsing and error handling."""

    def test_missing_pcb_file_returns_error(self, tmp_path):
        """Non-existent PCB file should produce exit code 1."""
        fake_pcb = str(tmp_path / "nonexistent.kicad_pcb")
        rc = export_main([fake_pcb])
        assert rc == 1

    def test_dry_run_no_files_created(self, tmp_path):
        """--dry-run should not create the output directory."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        out_dir = tmp_path / "output"
        rc = export_main([str(pcb), "--dry-run", "-o", str(out_dir)])

        assert rc == 0
        assert not out_dir.exists()

    def test_dry_run_output_lists_files(self, tmp_path, capsys):
        """--dry-run should print the files that would be generated."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        rc = export_main([str(pcb), "--dry-run", "-o", str(tmp_path / "out")])
        assert rc == 0

        captured = capsys.readouterr()
        assert "Dry run" in captured.out
        assert "bom_jlcpcb.csv" in captured.out
        assert "cpl_jlcpcb.csv" in captured.out
        assert "manifest.json" in captured.out
        assert "kicad_project.zip" in captured.out

    @pytest.mark.parametrize(
        ("entrypoint", "prefix"),
        [(kct_main, ["export"]), (export_main, [])],
        ids=["unified", "standalone"],
    )
    def test_padded_manufacturer_alias_in_dry_run(self, tmp_path, capsys, entrypoint, prefix):
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        assert entrypoint([*prefix, str(pcb), "--mfr", " JLC ", "--dry-run"]) == 0
        output = capsys.readouterr().out
        assert "bom_jlc.csv" in output
        assert "cpl_jlc.csv" in output


class TestExportCmdIntegration:
    """Integration tests that mock the assembly pipeline."""

    def test_project_root_reaches_manufacturing_package(self, tmp_path, monkeypatch, capsys):
        from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

        board = tmp_path / "assembly/kicad/board.kicad_pcb"
        board.parent.mkdir(parents=True)
        board.write_text("(kicad_pcb)")
        seen = []

        def dry_run(package, output_dir, dry_run):
            seen.append(package.config.project_root)
            return ManufacturingResult(output_dir=output_dir)

        monkeypatch.setattr(ManufacturingPackage, "export", dry_run)
        monkeypatch.chdir(tmp_path)
        assert export_main([str(board), "--dry-run"]) == 0
        assert export_main([str(board), "--project-root", "assembly", "--dry-run"]) == 0
        unrelated = tmp_path / "elsewhere"
        unrelated.mkdir()
        assert export_main([str(board), "--project-root", str(unrelated), "--dry-run"]) == 1
        assert "--project-root must be a directory containing" in capsys.readouterr().err
        assert seen == [None, board.parents[1].resolve()]

    def test_full_export_with_mocked_assembly(self, tmp_path, monkeypatch):
        """Test full export pipeline with mocked assembly."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        (project_dir / "board.kicad_pro").write_text("{}")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            cpl_path = od / "cpl_jlcpcb.csv"
            cpl_path.write_text("Designator,Val,Package,Mid X,Mid Y,Rotation,Layer\n")
            return assembly.AssemblyPackageResult(
                output_dir=od,
                bom_path=bom_path,
                pnp_path=cpl_path,
            )

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        out_dir = tmp_path / "manufacturing"

        rc = export_main(
            [
                str(pcb),
                "--mfr",
                "jlcpcb",
                "-o",
                str(out_dir),
                "--no-report",
                "--skip-preflight",
            ]
        )

        assert rc == 0
        assert out_dir.exists()

        # Check generated files
        assert (out_dir / "bom_jlcpcb.csv").exists()
        assert (out_dir / "cpl_jlcpcb.csv").exists()
        assert (out_dir / "kicad_project.zip").exists()
        assert (out_dir / "manifest.json").exists()

    def test_no_bom_flag(self, tmp_path, monkeypatch):
        """--no-bom should skip BOM generation."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            result = assembly.AssemblyPackageResult(output_dir=od)
            # BOM should not be generated since include_bom is False
            assert not self.config.include_bom
            return result

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        rc = export_main(
            [
                str(pcb),
                "--no-bom",
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0

    def test_manufacturer_pcbway(self, tmp_path, monkeypatch):
        """--mfr pcbway should be passed through correctly."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        # Sibling schematic is required for the default schematic-sourced
        # BOM path -- AssemblyPackage now fails fast without it.
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        captured_manufacturer = {}

        original_init = assembly.AssemblyPackage.__init__

        def spy_init(self, pcb_path, schematic_path=None, manufacturer="jlcpcb", config=None):
            captured_manufacturer["value"] = manufacturer
            original_init(self, pcb_path, schematic_path, manufacturer, config)

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "__init__", spy_init)
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        rc = export_main(
            [
                str(pcb),
                "--mfr",
                "pcbway",
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        assert captured_manufacturer["value"] == "pcbway"


class TestExportCmdPurchasingList:
    """Issue #10431: the console names the purchasing list and its open selections."""

    @staticmethod
    def _project(tmp_path, purchasing):
        from kicad_tools.export import assembly
        from tests.test_manufacturing_package import _fuse_assembly_export

        project = tmp_path / "project"
        project.mkdir()
        pcb = project / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project / "board.kicad_sch").write_text("(kicad_sch)")
        (project / "project.kct").write_text(
            "kct_version: '1.0'\nproject:\n  name: Fuse bench controller\n" + purchasing
        )
        return pcb, assembly, _fuse_assembly_export

    @staticmethod
    def _export(monkeypatch, assembly, fake, pcb, out, *flags):
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake)
        return export_main(
            [str(pcb), "--mfr", "jlcpcb", "-o", str(out), "--no-report", "--skip-preflight", *flags]
        )

    def test_console_names_the_list_and_each_pending_selection(self, tmp_path, monkeypatch, capsys):
        from tests.test_manufacturing_package import FUSE_PURCHASING

        pcb, assembly, fake = self._project(tmp_path, FUSE_PURCHASING)

        rc = self._export(monkeypatch, assembly, fake, pcb, tmp_path / "out")

        console = capsys.readouterr().out
        assert rc == 0
        assert "[ok] Purchasing list: purchasing.json" in console
        assert "1 purchasing selection(s) still pending:" in console
        assert "  - 5 x 20 mm cartridge, DC" in console

    def test_console_is_silent_without_a_list(self, tmp_path, monkeypatch, capsys):
        pcb, assembly, fake = self._project(tmp_path, "")

        rc = self._export(monkeypatch, assembly, fake, pcb, tmp_path / "out")

        assert rc == 0
        assert "Purchasing" not in capsys.readouterr().out

    def test_dry_run_lists_the_file(self, tmp_path, monkeypatch, capsys):
        from tests.test_manufacturing_package import FUSE_PURCHASING

        pcb, assembly, fake = self._project(tmp_path, FUSE_PURCHASING)
        out = tmp_path / "out"

        rc = self._export(monkeypatch, assembly, fake, pcb, out, "--dry-run")

        assert rc == 0
        assert "purchasing.json" in capsys.readouterr().out
        assert not out.exists()

    def test_invalid_row_fails_and_names_the_row(self, tmp_path, monkeypatch, capsys):
        pcb, assembly, fake = self._project(
            tmp_path,
            "purchasing:\n  - description: Cover\n    quantity: 3\n"
            "    manufacturer: Example Fuse Co\n    mpn: SYN-COVER-1\n"
            "  - description: 5 x 20 mm cartridge, DC\n    quantity: 0\n",
        )

        rc = self._export(monkeypatch, assembly, fake, pcb, tmp_path / "out")

        assert rc == 1
        assert "purchasing row 2 (5 x 20 mm cartridge, DC) quantity" in capsys.readouterr().err
        assert not (tmp_path / "out").exists()

    def test_invalid_row_fails_the_dry_run_too(self, tmp_path, monkeypatch, capsys):
        pcb, assembly, fake = self._project(
            tmp_path, "purchasing:\n  - description: Cover\n    quantity: 0\n"
        )
        out = tmp_path / "out"

        rc = self._export(monkeypatch, assembly, fake, pcb, out, "--dry-run")

        assert rc == 1
        assert "purchasing row 1 (Cover) quantity" in capsys.readouterr().err
        assert not out.exists()

    def test_dry_run_json_carries_the_error(self, tmp_path, monkeypatch, capsys):
        pcb, assembly, fake = self._project(
            tmp_path, "purchasing:\n  - description: Cover\n    quantity: 0\n"
        )
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake)

        rc = export_main([str(pcb), "--dry-run", "--format", "json", "-o", str(tmp_path / "out")])

        payload = json.loads(capsys.readouterr().out)
        assert rc == 1 and payload["dry_run"] is True
        [error] = payload["errors"]
        assert "purchasing row 1 (Cover) quantity" in error
        assert not (tmp_path / "out").exists()


class TestExportCmdFromMainParser:
    """Tests that the export command is properly wired into the main kct parser."""

    def test_parser_has_export_command(self):
        """The main parser should recognize 'export' as a subcommand."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb"])
        assert args.command == "export"
        assert args.export_pcb == "board.kicad_pcb"

    def test_parser_export_defaults(self):
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb"])
        assert args.export_mfr is None  # resolved at dispatch (Issue #6169)
        assert args.export_output is None
        assert args.export_dry_run is False
        assert args.export_no_report is False
        assert args.export_auto_lcsc is True
        assert args.export_no_auto_lcsc is False

    def test_parser_export_all_flags(self):
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(
            [
                "export",
                "board.kicad_pcb",
                "--mfr",
                "pcbway",
                "-o",
                "/tmp/out",
                "--sch",
                "board.kicad_sch",
                "--dry-run",
                "--no-report",
                "--no-gerbers",
                "--no-bom",
                "--no-cpl",
                "--no-project-zip",
                "--include-tht",
            ]
        )
        assert args.export_mfr == "pcbway"
        assert args.export_output == "/tmp/out"
        assert args.export_sch == "board.kicad_sch"
        assert args.export_dry_run is True
        assert args.export_no_report is True
        assert args.export_no_gerbers is True
        assert args.export_no_bom is True
        assert args.export_no_cpl is True
        assert args.export_no_project_zip is True
        assert args.export_include_tht is True

    def test_parser_export_no_auto_lcsc_flag(self):
        """--no-auto-lcsc should set export_no_auto_lcsc to True."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb", "--no-auto-lcsc"])
        assert args.export_no_auto_lcsc is True
        # --auto-lcsc default is still True (separate dest)
        assert args.export_auto_lcsc is True

    def test_parser_export_auto_lcsc_flag(self):
        """--auto-lcsc should be explicitly recognized."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb", "--auto-lcsc"])
        assert args.export_auto_lcsc is True
        assert args.export_no_auto_lcsc is False

    def test_dispatch_forwards_no_auto_lcsc(self, tmp_path, monkeypatch):
        """--no-auto-lcsc should be forwarded through dispatch to export_cmd."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        captured_argv = {}

        import kicad_tools.cli.export_cmd as export_mod

        original_main = export_mod.main

        def spy_main(argv=None):
            captured_argv["value"] = argv
            return original_main(argv)

        monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)

        from kicad_tools.cli import main as cli_main

        rc = cli_main(
            ["export", str(pcb), "--no-auto-lcsc", "--dry-run", "-o", str(tmp_path / "out")]
        )
        assert rc == 0
        assert "--no-auto-lcsc" in captured_argv["value"]

    def test_parser_strict_preflight_flag(self):
        """--strict-preflight should be parsed correctly."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb", "--strict-preflight"])
        assert args.export_strict_preflight is True

    def test_parser_strict_preflight_default_false(self):
        """--strict-preflight should default to False."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb"])
        assert args.export_strict_preflight is False

    def test_dispatch_forwards_strict_preflight(self, tmp_path, monkeypatch):
        """--strict-preflight should be forwarded through dispatch to export_cmd."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        captured_argv = {}

        import kicad_tools.cli.export_cmd as export_mod

        original_main = export_mod.main

        def spy_main(argv=None):
            captured_argv["value"] = argv
            return original_main(argv)

        monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)

        from kicad_tools.cli import main as cli_main

        rc = cli_main(
            ["export", str(pcb), "--strict-preflight", "--dry-run", "-o", str(tmp_path / "out")]
        )
        assert rc == 0
        assert "--strict-preflight" in captured_argv["value"]

    def test_dispatch_wiring(self, tmp_path, monkeypatch):
        """Verify that 'kct export ...' dispatches to export_cmd.main."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.cli import main as cli_main

        # Just test dry-run to avoid needing kicad-cli
        rc = cli_main(["export", str(pcb), "--dry-run", "-o", str(tmp_path / "out")])
        assert rc == 0


class TestExportCmdStrictPreflight:
    """Tests for --strict-preflight flag behavior."""

    def test_strict_preflight_parsed(self, tmp_path):
        """--strict-preflight flag should be parsed by export_cmd."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        # dry-run to avoid needing kicad-cli
        rc = export_main([str(pcb), "--strict-preflight", "--dry-run", "-o", str(tmp_path / "out")])
        assert rc == 0


class TestExportCmdIncludeTHT:
    """Tests for the --include-tht CLI flag."""

    def test_include_tht_flag_accepted(self, tmp_path):
        """--include-tht should be a recognized flag."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        rc = export_main([str(pcb), "--include-tht", "--dry-run", "-o", str(tmp_path / "out")])
        assert rc == 0

    def test_include_tht_sets_pnp_config(self, tmp_path, monkeypatch):
        """--include-tht should set exclude_tht=False on PnPExportConfig."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        # Sibling schematic is required for the default schematic-sourced
        # BOM path -- AssemblyPackage now fails fast without it.
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        captured_config = {}

        original_init = assembly.AssemblyPackage.__init__

        def spy_init(self, pcb_path, schematic_path=None, manufacturer="jlcpcb", config=None):
            captured_config["pnp_config"] = config.pnp_config if config else None
            original_init(self, pcb_path, schematic_path, manufacturer, config)

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "__init__", spy_init)
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        rc = export_main(
            [
                str(pcb),
                "--include-tht",
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        assert captured_config["pnp_config"] is not None
        assert captured_config["pnp_config"].exclude_tht is False

    def test_without_include_tht_no_pnp_config(self, tmp_path, monkeypatch):
        """Without --include-tht, pnp_config should be None (formatter default applies)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        # Sibling schematic is required for the default schematic-sourced
        # BOM path -- AssemblyPackage now fails fast without it.
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")

        from kicad_tools.export import assembly

        captured_config = {}

        original_init = assembly.AssemblyPackage.__init__

        def spy_init(self, pcb_path, schematic_path=None, manufacturer="jlcpcb", config=None):
            captured_config["pnp_config"] = config.pnp_config if config else None
            original_init(self, pcb_path, schematic_path, manufacturer, config)

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "__init__", spy_init)
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        rc = export_main(
            [
                str(pcb),
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        assert captured_config["pnp_config"] is None


class TestFindPcbForExport:
    """Tests for the _find_pcb_for_export helper function."""

    def test_prefers_routed_file(self, tmp_path):
        """When both routed and unrouted PCB files exist, prefer the routed one."""
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        unrouted = tmp_path / "board.kicad_pcb"
        unrouted.write_text("(kicad_pcb)")
        routed = output_dir / "board_routed.kicad_pcb"
        routed.write_text("(kicad_pcb)")

        result = _find_pcb_for_export(tmp_path)
        assert result == routed

    def test_falls_back_to_unrouted(self, tmp_path):
        """When only an unrouted PCB file exists, use it."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        result = _find_pcb_for_export(tmp_path)
        assert result == pcb

    def test_returns_none_for_empty_directory(self, tmp_path):
        """Empty directory should return None."""
        result = _find_pcb_for_export(tmp_path)
        assert result is None

    def test_ignores_backup_files(self, tmp_path):
        """Backup files (*-bak.kicad_pcb) should be excluded."""
        bak = tmp_path / "board-bak.kicad_pcb"
        bak.write_text("(kicad_pcb)")

        result = _find_pcb_for_export(tmp_path)
        assert result is None

    def test_only_backup_files_returns_none(self, tmp_path):
        """Directory with only backup files should return None."""
        (tmp_path / "board-bak.kicad_pcb").write_text("(kicad_pcb)")
        (tmp_path / "other-bak.kicad_pcb").write_text("(kicad_pcb)")

        result = _find_pcb_for_export(tmp_path)
        assert result is None

    def test_searches_subdirectories(self, tmp_path):
        """Should find PCB files in nested subdirectories."""
        sub = tmp_path / "output"
        sub.mkdir()
        pcb = sub / "board_routed.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        result = _find_pcb_for_export(tmp_path)
        assert result == pcb


class TestExportCmdDirectoryInput:
    """Tests for directory path input to kct export."""

    def test_directory_with_routed_pcb_dry_run(self, tmp_path):
        """Directory containing a routed PCB should work with --dry-run."""
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        routed = output_dir / "board_routed.kicad_pcb"
        routed.write_text("(kicad_pcb)")

        rc = export_main([str(tmp_path), "--dry-run", "-o", str(tmp_path / "mfg")])
        assert rc == 0

    def test_directory_with_only_unrouted_pcb_dry_run(self, tmp_path):
        """Directory with only unrouted PCB should work."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        rc = export_main([str(tmp_path), "--dry-run", "-o", str(tmp_path / "mfg")])
        assert rc == 0

    def test_directory_with_no_pcb_returns_error(self, tmp_path, capsys):
        """Empty directory should return exit code 1 with helpful message."""
        rc = export_main([str(tmp_path)])
        assert rc == 1

        captured = capsys.readouterr()
        assert "No .kicad_pcb file found" in captured.err
        assert "Hint:" in captured.err

    def test_explicit_pcb_path_still_works(self, tmp_path):
        """Direct file path should behave as before (regression check)."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        rc = export_main([str(pcb), "--dry-run", "-o", str(tmp_path / "mfg")])
        assert rc == 0

    def test_wrong_file_extension_returns_error(self, tmp_path, capsys):
        """Non-.kicad_pcb file should return exit code 1."""
        wrong = tmp_path / "board.txt"
        wrong.write_text("not a pcb")

        rc = export_main([str(wrong)])
        assert rc == 1

        captured = capsys.readouterr()
        assert "Expected .kicad_pcb file" in captured.err

    def test_directory_prefers_routed_over_unrouted(self, tmp_path, capsys):
        """When both routed and unrouted exist, routed is selected for export."""
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (tmp_path / "board.kicad_pcb").write_text("(kicad_pcb)")
        routed = output_dir / "board_routed.kicad_pcb"
        routed.write_text("(kicad_pcb)")

        rc = export_main([str(tmp_path), "--dry-run", "-o", str(tmp_path / "mfg")])
        assert rc == 0

        captured = capsys.readouterr()
        # The dry-run output should reference the output directory,
        # confirming we got past the directory resolution step
        assert "Dry run" in captured.out


class TestExportCmdKeepVersions:
    """Tests for --keep-versions CLI flag."""

    def test_keep_versions_flag_accepted(self, tmp_path):
        """--keep-versions should be a recognized flag."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        rc = export_main([str(pcb), "--keep-versions", "--dry-run", "-o", str(tmp_path / "out")])
        assert rc == 0

    def test_default_is_flat_output(self, tmp_path, monkeypatch):
        """Without --keep-versions, latest_report_only should be True (flat output)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export.manufacturing import ManufacturingPackage

        captured_config = {}

        original_init = ManufacturingPackage.__init__

        def spy_init(self, pcb_path, schematic_path=None, manufacturer="jlcpcb", config=None):
            captured_config["latest_report_only"] = config.latest_report_only if config else None
            original_init(self, pcb_path, schematic_path, manufacturer, config)

        def fake_export(self, output_dir=None, *, dry_run=False):
            from kicad_tools.export.manufacturing import ManufacturingResult

            od = Path(output_dir) if output_dir else self.config.output_dir
            return ManufacturingResult(output_dir=od)

        monkeypatch.setattr(ManufacturingPackage, "__init__", spy_init)
        monkeypatch.setattr(ManufacturingPackage, "export", fake_export)

        rc = export_main([str(pcb), "--no-report", "--skip-preflight", "-o", str(tmp_path / "out")])
        assert rc == 0
        assert captured_config["latest_report_only"] is True


class TestExportCmdKeepGerberFiles:
    """Tests for --keep-gerber-files CLI flag."""

    def test_keep_gerber_files_flag_accepted(self, tmp_path):
        """--keep-gerber-files should be a recognized flag."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        rc = export_main(
            [str(pcb), "--keep-gerber-files", "--dry-run", "-o", str(tmp_path / "out")]
        )
        assert rc == 0

    def test_keep_gerber_files_sets_gerber_config(self, tmp_path, monkeypatch):
        """--keep-gerber-files should set clean_after_zip=False on GerberConfig."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export.manufacturing import ManufacturingPackage

        captured_config = {}

        original_init = ManufacturingPackage.__init__

        def spy_init(self, pcb_path, schematic_path=None, manufacturer="jlcpcb", config=None):
            captured_config["gerber_config"] = config.gerber_config if config else None
            original_init(self, pcb_path, schematic_path, manufacturer, config)

        def fake_export(self, output_dir=None, *, dry_run=False):
            from kicad_tools.export.manufacturing import ManufacturingResult

            od = Path(output_dir) if output_dir else self.config.output_dir
            return ManufacturingResult(output_dir=od)

        monkeypatch.setattr(ManufacturingPackage, "__init__", spy_init)
        monkeypatch.setattr(ManufacturingPackage, "export", fake_export)

        rc = export_main(
            [
                str(pcb),
                "--keep-gerber-files",
                "--no-report",
                "--skip-preflight",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        assert captured_config["gerber_config"] is not None
        assert captured_config["gerber_config"].clean_after_zip is False


class TestExportCmdSchematicAutoDiscovery:
    """Regression tests for issue #2741 -- sibling .kicad_sch discovery.

    The original symptom was 'absolute --pcb path yields 6/8 files instead
    of 8'.  The curator narrowed the real bug to two underlying gaps:

    1. ``find_schematic`` was assumed to be CWD-sensitive (it is not).
       This test confirms an absolute PCB path resolves the sibling
       schematic identically whether the CWD is the board dir or not.

    2. When the schematic genuinely cannot be auto-discovered (e.g. the
       PCB was copied to a directory with no sibling schematic), the old
       code silently wrote a partial package (Gerbers/CPL/Report/etc.) to
       disk and then surfaced a BOM error in stderr.  The fix makes
       ``AssemblyPackage.__init__`` fail fast, so nothing is written.
    """

    def test_absolute_pcb_path_outside_cwd_produces_full_package(self, tmp_path, monkeypatch):
        """Running kct export with an absolute --pcb path from an unrelated
        CWD must still discover the sibling .kicad_sch and produce a full
        package (no missing BOM).
        """
        # Project lives in board_dir; we will run from cwd_dir (different).
        board_dir = tmp_path / "boards" / "stm32_devboard" / "output"
        board_dir.mkdir(parents=True)
        # _routed suffix exercises the SCHEMATIC_STRIP_SUFFIXES path.
        pcb = board_dir / "stm32_devboard_routed.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        sch = board_dir / "stm32_devboard.kicad_sch"
        sch.write_text("(kicad_sch)")

        cwd_dir = tmp_path / "elsewhere"
        cwd_dir.mkdir()
        monkeypatch.chdir(cwd_dir)

        from kicad_tools.export import assembly

        captured_schematic = {}

        original_init = assembly.AssemblyPackage.__init__

        def spy_init(self, pcb_path, schematic_path=None, manufacturer="jlcpcb", config=None):
            original_init(self, pcb_path, schematic_path, manufacturer, config)
            captured_schematic["value"] = self.schematic_path

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            cpl_path = od / "cpl_jlcpcb.csv"
            cpl_path.write_text("Designator\n")
            return assembly.AssemblyPackageResult(
                output_dir=od,
                bom_path=bom_path,
                pnp_path=cpl_path,
            )

        monkeypatch.setattr(assembly.AssemblyPackage, "__init__", spy_init)
        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        out_dir = tmp_path / "out_abs"
        rc = export_main(
            [
                str(pcb.resolve()),  # absolute, outside CWD
                "--no-report",
                "--skip-preflight",
                "-o",
                str(out_dir),
            ]
        )

        assert rc == 0
        # The schematic was auto-discovered via _routed stripping
        assert captured_schematic["value"] == sch
        # Manifest contains the BOM (the original missing artefact)
        assert (out_dir / "bom_jlcpcb.csv").exists()
        assert (out_dir / "manifest.json").exists()

    def test_missing_sibling_schematic_fails_fast(self, tmp_path, capsys):
        """When a .kicad_pcb has no discoverable sibling .kicad_sch and
        the default schematic-sourced BOM is selected, kct export must:

        - return a non-zero exit code,
        - print an error naming the PCB stem and suggesting --sch /
          --bom-source pcb, and
        - leave no partial package on disk (no Gerbers, no CPL, no
          manifest, no project zip, no README).
        """
        orphan_dir = tmp_path / "orphan"
        orphan_dir.mkdir()
        pcb = orphan_dir / "orphan_pcb.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        # No sibling .kicad_sch, no .kicad_pro -- discovery cannot succeed.

        out_dir = tmp_path / "out"
        rc = export_main(
            [
                str(pcb),
                "--no-report",
                "--skip-preflight",
                "-o",
                str(out_dir),
            ]
        )

        assert rc == 1

        captured = capsys.readouterr()
        combined = captured.out + captured.err
        # Error names the PCB stem and the remediation hints
        assert "Schematic file not found" in combined
        assert "orphan_pcb" in combined
        assert ("--sch" in combined) or ("--bom-source pcb" in combined)

        # No partial package on disk: AssemblyPackage construction failed
        # before mkdir, so nothing should have been written.
        if out_dir.exists():
            written = list(out_dir.iterdir())
            assert written == [], (
                f"Expected no partial package on disk, found: {[p.name for p in written]}"
            )

    def test_merge_lcsc_from_missing_file_precedence(self, tmp_path, capsys):
        """A missing --merge-lcsc-from errors, unless --no-merge-lcsc wins (#8260)."""
        pcb = tmp_path / "b.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        missing = str(tmp_path / "nope.csv")
        base = [str(pcb), "--no-report", "--skip-preflight", "-o", str(tmp_path / "out")]

        assert export_main([*base, "--merge-lcsc-from", missing]) == 1
        assert "--merge-lcsc-from file not found" in capsys.readouterr().err

        export_main([*base, "--no-merge-lcsc", "--merge-lcsc-from", missing])
        assert "--merge-lcsc-from file not found" not in capsys.readouterr().err

    def test_missing_schematic_with_bom_source_pcb_succeeds(self, tmp_path, monkeypatch):
        """``--bom-source pcb`` is the documented escape hatch for the
        missing-schematic case.  It must not fail in AssemblyPackage.__init__.
        """
        orphan_dir = tmp_path / "orphan"
        orphan_dir.mkdir()
        pcb = orphan_dir / "orphan_pcb.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        out_dir = tmp_path / "out"
        rc = export_main(
            [
                str(pcb),
                "--bom-source",
                "pcb",
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "-o",
                str(out_dir),
            ]
        )
        assert rc == 0

    def test_missing_schematic_with_no_bom_succeeds(self, tmp_path, monkeypatch):
        """``--no-bom`` should likewise bypass the schematic requirement."""
        orphan_dir = tmp_path / "orphan"
        orphan_dir.mkdir()
        pcb = orphan_dir / "orphan_pcb.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            return assembly.AssemblyPackageResult(output_dir=od)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

        out_dir = tmp_path / "out"
        rc = export_main(
            [
                str(pcb),
                "--no-bom",
                "--no-report",
                "--no-project-zip",
                "--skip-preflight",
                "-o",
                str(out_dir),
            ]
        )
        assert rc == 0


class TestExportDRCSafetyFloor:
    """CLI-level tests for the connectivity safety floor (#3912)."""

    @staticmethod
    def _patch_assembly(monkeypatch):
        from kicad_tools.export import assembly

        def fake_export(self, output_dir=None):
            od = Path(output_dir) if output_dir else self.config.output_dir
            od.mkdir(parents=True, exist_ok=True)
            bom_path = od / "bom_jlcpcb.csv"
            bom_path.write_text("Comment,Designator,Footprint,LCSC Part #\n")
            return assembly.AssemblyPackageResult(output_dir=od, bom_path=bom_path)

        monkeypatch.setattr(assembly.AssemblyPackage, "export", fake_export)

    @staticmethod
    def _write_shorting_drc_report(path: Path) -> None:
        import json

        path.write_text(
            json.dumps(
                {
                    "file": "board.kicad_pcb",
                    "manufacturer": "jlcpcb",
                    "summary": {"errors": 1, "warnings": 0, "passed": False},
                    "violations": [
                        {
                            "rule_id": "shorting_items",
                            "severity": "error",
                            "message": "Two items share a net (GND / PHASE_A)",
                            "items": ["Track [GND]", "Track [PHASE_A]"],
                        }
                    ],
                }
            )
        )

    def test_skip_preflight_blocks_on_drc_shorts(self, tmp_path, monkeypatch):
        """`kct export --skip-preflight` on a shorted board must return 1."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        self._write_shorting_drc_report(project_dir / "drc_report.json")

        self._patch_assembly(monkeypatch)

        out_dir = tmp_path / "manufacturing"
        rc = export_main(
            [
                str(pcb),
                "--mfr",
                "jlcpcb",
                "-o",
                str(out_dir),
                "--no-report",
                "--skip-preflight",
            ]
        )

        assert rc == 1, "Export must exit non-zero on net shorts"
        # No manifest should have been written -- export aborted before assembly.
        assert not (out_dir / "manifest.json").exists()

    def test_skip_drc_floor_allows_shorted_export(self, tmp_path, monkeypatch):
        """`--skip-drc-floor` bypasses the floor and exits 0 (escape hatch)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        self._write_shorting_drc_report(project_dir / "drc_report.json")

        self._patch_assembly(monkeypatch)

        out_dir = tmp_path / "manufacturing"
        rc = export_main(
            [
                str(pcb),
                "--mfr",
                "jlcpcb",
                "-o",
                str(out_dir),
                "--no-report",
                "--skip-preflight",
                "--skip-drc-floor",
            ]
        )

        assert rc == 0, "Escape hatch should allow export despite shorts"
        assert (out_dir / "manifest.json").exists()

    def test_skip_preflight_clean_board_still_exports(self, tmp_path, monkeypatch):
        """`--skip-preflight` on a board with no DRC report exits 0 (no regression)."""
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        pcb = project_dir / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        (project_dir / "board.kicad_sch").write_text("(kicad_sch)")
        # No drc_report.json -- floor is a no-op.

        self._patch_assembly(monkeypatch)

        out_dir = tmp_path / "manufacturing"
        rc = export_main(
            [
                str(pcb),
                "--mfr",
                "jlcpcb",
                "-o",
                str(out_dir),
                "--no-report",
                "--skip-preflight",
            ]
        )

        assert rc == 0
        assert (out_dir / "manifest.json").exists()

    def test_parser_skip_drc_floor_flag(self):
        """--skip-drc-floor parses to export_skip_drc_floor=True."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb", "--skip-drc-floor"])
        assert args.export_skip_drc_floor is True

    def test_parser_skip_drc_floor_default_false(self):
        """--skip-drc-floor defaults to False."""
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb"])
        assert args.export_skip_drc_floor is False

    def test_dispatch_forwards_skip_drc_floor(self, tmp_path, monkeypatch):
        """--skip-drc-floor should be forwarded through dispatch to export_cmd."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        captured = {}

        def spy_main(argv=None):
            captured["argv"] = argv
            return 0

        monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)

        from kicad_tools.cli import main as cli_main

        cli_main(["export", str(pcb), "--skip-drc-floor"])
        assert "--skip-drc-floor" in captured["argv"]


class TestExportStackupIdUnifiedParser:
    """Issue #6881: ``kct export --stackup-id`` via the unified parser."""

    def test_unified_parser_accepts_stackup_id(self):
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        args = parser.parse_args(["export", "board.kicad_pcb", "--stackup-id", "JLC04161H-3313"])
        assert args.export_stackup_id == "JLC04161H-3313"

    def test_unified_parser_stackup_id_defaults_to_none(self):
        from kicad_tools.cli.parser import create_parser

        args = create_parser().parse_args(["export", "board.kicad_pcb"])
        assert args.export_stackup_id is None

    def test_unified_parser_rejects_unknown_stackup_id(self):
        import pytest

        from kicad_tools.cli.parser import create_parser

        with pytest.raises(SystemExit):
            create_parser().parse_args(["export", "board.kicad_pcb", "--stackup-id", "BOGUS"])

    def test_help_lists_stackup_id_with_shared_choices(self):
        from kicad_tools.cli.export_cmd import STACKUP_ID_CHOICES, STACKUP_ID_HELP
        from kicad_tools.cli.parser import create_parser

        parser = create_parser()
        export_sub = _unified_export_subparser(parser)
        action = _option_actions(export_sub)["--stackup-id"]
        assert list(action.choices) == list(STACKUP_ID_CHOICES)
        assert action.help == STACKUP_ID_HELP
        assert "--stackup-id" in export_sub.format_help()

    def test_stackup_choices_are_real_factory_constructions(self):
        from kicad_tools.cli.export_cmd import STACKUP_ID_CHOICES
        from kicad_tools.physics import Stackup

        for identifier in STACKUP_ID_CHOICES:
            assert Stackup.jlcpcb_named(identifier).construction["factory_id"] == identifier

    def test_dispatch_reaches_stackup_verification(self, tmp_path, monkeypatch):
        """``kct export --stackup-id`` must reach stackup_ordering_record."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        from kicad_tools.export import stackup as stackup_mod

        seen = {}

        def fake_record(pcb_path, factory_id):
            seen["factory_id"] = factory_id
            return {"pcb_sha256": "0" * 64}

        monkeypatch.setattr(stackup_mod, "stackup_ordering_record", fake_record)

        from kicad_tools.cli import main as cli_main

        rc = cli_main(
            [
                "export",
                str(pcb),
                "--mfr",
                "jlcpcb",
                "--stackup-id",
                "JLC04161H-7628",
                "--dry-run",
                "-o",
                str(tmp_path / "out"),
            ]
        )
        assert rc == 0
        assert seen["factory_id"] == "JLC04161H-7628"

    def test_dispatch_forwards_previously_missing_flags(self, tmp_path, monkeypatch):
        """Flags added for parity must also be forwarded to export_cmd."""
        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")

        captured = {}

        def spy_main(argv=None):
            captured["argv"] = argv
            return 0

        monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)

        from kicad_tools.cli import main as cli_main

        rc = cli_main(
            [
                "export",
                str(pcb),
                "--stackup-id",
                "JLC04161H-3313",
                "--no-spec",
                "--no-merge-lcsc",
                "--allow-unbuildable-bom",
                "--bom-source",
                "pcb",
            ]
        )
        assert rc == 0
        argv = captured["argv"]
        assert argv[argv.index("--stackup-id") + 1] == "JLC04161H-3313"
        assert "--no-spec" in argv
        assert "--no-merge-lcsc" in argv
        assert "--allow-unbuildable-bom" in argv
        assert argv[argv.index("--bom-source") + 1] == "pcb"

        # And the forwarded argv parses cleanly on the standalone parser.
        from kicad_tools.cli.export_cmd import build_parser

        ns = build_parser().parse_args(argv)
        assert ns.stackup_id == "JLC04161H-3313"
        assert ns.no_spec and ns.no_merge_lcsc and ns.allow_unbuildable_bom
        assert ns.bom_source == "pcb"


class TestExportParserParity:
    """Issue #6881: the unified ``export`` subparser must expose every option
    the standalone export_cmd parser defines, with matching choices."""

    def test_every_standalone_option_exists_in_unified_parser(self):
        from kicad_tools.cli.export_cmd import build_parser
        from kicad_tools.cli.parser import create_parser

        standalone = _option_actions(build_parser())
        unified = _option_actions(_unified_export_subparser(create_parser()))

        missing = sorted(set(standalone) - set(unified))
        assert not missing, f"unified `kct export` is missing options: {missing}"

    def test_choices_match_between_parsers(self):
        from kicad_tools.cli.export_cmd import build_parser
        from kicad_tools.cli.parser import create_parser

        standalone = _option_actions(build_parser())
        unified = _option_actions(_unified_export_subparser(create_parser()))

        for opt, action in standalone.items():
            if action.choices is None:
                continue
            assert list(unified[opt].choices) == list(action.choices), opt


def _unified_export_subparser(parser):
    import argparse

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices["export"]
    raise AssertionError("no subparsers on unified kct parser")


def _option_actions(parser):
    """Map every option string (e.g. ``--mfr``, ``-m``) to its action."""
    out = {}
    for action in parser._actions:
        if action.option_strings and action.dest != "help":
            for opt in action.option_strings:
                out[opt] = action
    return out


# Issue #6895: parity only proves a flag is *declared* on both parsers. These
# cases prove ``_run_export_command`` actually forwards each parsed value into
# the argv ``export_cmd.main`` consumes.  dest -> (CLI args, expected value).
_EXPORT_PASS_THROUGH_CASES = {
    "stackup_id": (["--stackup-id", "JLC04161H-3313"], "JLC04161H-3313"),
    "mfr": (["--mfr", "pcbway"], "pcbway"),
    "output": (["-o", "build/out"], "build/out"),
    "sch": (["--sch", "board.kicad_sch"], "board.kicad_sch"),
    "dry_run": (["--dry-run"], True),
    "no_report": (["--no-report"], True),
    "no_gerbers": (["--no-gerbers"], True),
    "no_bom": (["--no-bom"], True),
    "no_cpl": (["--no-cpl"], True),
    "no_project_zip": (["--no-project-zip"], True),
    "no_ampacity_rules": (["--no-ampacity-rules"], True),
    "use_project_rules": (["--use-project-rules"], True),
    "no_silk_fix": (["--no-silk-fix"], True),
    "keep_versions": (["--keep-versions"], True),
    "keep_build_artifacts": (["--keep-build-artifacts"], True),
    "keep_gerber_files": (["--keep-gerber-files"], True),
    "no_auto_lcsc": (["--no-auto-lcsc"], True),
    "no_spec": (["--no-spec"], True),
    "spec": (["--spec", "project.kct"], "project.kct"),
    "project_root": (["--project-root", "assembly"], "assembly"),
    "no_merge_lcsc": (["--no-merge-lcsc"], True),
    "merge_lcsc_from": (["--merge-lcsc-from", "prev_bom.csv"], "prev_bom.csv"),
    "skip_preflight": (["--skip-preflight"], True),
    "skip_drc_floor": (["--skip-drc-floor"], True),
    "strict_preflight": (["--strict-preflight"], True),
    "assembly_tier": (["--assembly-tier", "standard"], "standard"),
    "boards": (["--boards", "20"], 20),
    "allow_unbuildable_bom": (["--allow-unbuildable-bom"], True),
    "skip_drc": (["--skip-drc"], True),
    "skip_erc": (["--skip-erc"], True),
    "drc_report": (["--drc-report", "drc.json"], "drc.json"),
    "erc_report": (["--erc-report", "erc.json"], "erc.json"),
    "bom_source": (["--bom-source", "pcb"], "pcb"),
    "vscore_layer": (
        ["--vscore-layer", "F.Cu", "--vscore-layer", "B.Cu"],
        ["F.Cu", "B.Cu"],
    ),
    "include_tht": (["--include-tht"], True),
    "smt_only": (["--smt-only"], True),
    "via_land_overlap": (["--via-land-overlap"], True),
    "verify_reviewed_copper": (["--verify-reviewed-copper"], True),
    # Issue #10995: the exposed space screen's four inputs, all or none.
    "exposed_space_reduction_pct": (["--exposed-space-reduction", "30"], 30.0),
    "exposed_space_target_mm": (["--exposed-space-target", "2.5"], 2.5),
    "exposed_space_reduction_source": (
        ["--exposed-space-reduction-source", "https://fab.example/tolerances"],
        "https://fab.example/tolerances",
    ),
    "exposed_space_target_source": (
        ["--exposed-space-target-source", "project routing class"],
        "project routing class",
    ),
    # Issue #11008: the absolute edge allowance's three inputs, all or none.
    "exposed_space_edge_allowance_mm": (["--exposed-space-edge-allowance", "0.0254"], 0.0254),
    "exposed_space_edge_interpretation": (
        ["--exposed-space-edge-interpretation", "per_edge"],
        "per_edge",
    ),
    "exposed_space_edge_source": (["--exposed-space-edge-source", "APCB matrix"], "APCB matrix"),
    # Issue #11280: a named pad pair, repeatable; the standalone parser validates it.
    "pad_pair": (
        ["--pad-pair", "J2.1:R53.2:3.05", "--pad-pair", "J2.5:R64.2"],
        [
            PadPair(("J2", "1"), ("R53", "2"), 3.05),
            PadPair(("J2", "5"), ("R64", "2")),
        ],
    ),
    "output_format": (["--format", "json"], "json"),
    # Issue #11453: the plated-hole inspection sheet, opt-in.
    "plated_slot_inspection": (["--plated-slot-inspection"], True),
    "plated_hole_inspection": (["--plated-hole-inspection"], True),
    # Issue #11919: ship no 3D bodies in the editable project.
    "no_project_models": (["--no-project-models"], True),
}

# Dests with no non-default value reachable from the CLI.  ``--auto-lcsc`` is a
# store_true with default=True, so it cannot be switched by itself; its off
# direction is covered by ``no_auto_lcsc`` above.
_EXPORT_PASS_THROUGH_EXEMPT = {"auto_lcsc"}


class TestExportFlagPassThrough:
    """Issue #6895: every standalone export flag survives ``kct export``."""

    @staticmethod
    def _forwarded_namespace(tmp_path, monkeypatch, cli_args):
        from kicad_tools.cli import main as cli_main
        from kicad_tools.cli.export_cmd import build_parser

        pcb = tmp_path / "board.kicad_pcb"
        pcb.write_text("(kicad_pcb)")
        captured = {}

        def spy_main(argv=None):
            captured["argv"] = argv
            return 0

        monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)
        assert cli_main(["export", str(pcb), *cli_args]) == 0
        return build_parser().parse_args(captured["argv"])

    def test_completeness_guard(self):
        """A new standalone flag must get a pass-through case (or an exemption)."""
        from kicad_tools.cli.export_cmd import build_parser

        dests = {a.dest for a in build_parser()._actions if a.option_strings and a.dest != "help"}
        covered = set(_EXPORT_PASS_THROUGH_CASES) | _EXPORT_PASS_THROUGH_EXEMPT
        assert dests == covered, (
            f"uncovered standalone export flags: {sorted(dests - covered)}; "
            f"stale cases: {sorted(covered - dests)}"
        )

    @pytest.mark.parametrize("dest", sorted(_EXPORT_PASS_THROUGH_CASES))
    def test_flag_is_forwarded(self, dest, tmp_path, monkeypatch):
        from kicad_tools.cli.export_cmd import build_parser

        cli_args, expected = _EXPORT_PASS_THROUGH_CASES[dest]
        default = build_parser().get_default(dest)
        assert expected != default, f"{dest}: test value must differ from the default"

        ns = self._forwarded_namespace(tmp_path, monkeypatch, cli_args)
        assert getattr(ns, dest) == expected

    def test_defaults_when_no_flags_given(self, tmp_path, monkeypatch):
        """The 'off' direction: with no flags every forwarded dest keeps its default."""
        from kicad_tools.cli.export_cmd import build_parser

        ns = self._forwarded_namespace(tmp_path, monkeypatch, [])
        parser = build_parser()
        for dest in _EXPORT_PASS_THROUGH_CASES:
            if dest == "mfr":
                continue  # always forwarded; resolved from project.kct (#6169)
            assert getattr(ns, dest) == parser.get_default(dest), dest
        assert ns.auto_lcsc is True


def test_use_project_rules_needs_project_and_gerbers_for_explicit_verification(tmp_path, capsys):
    from kicad_tools.cli.export_cmd import main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    args = [str(pcb), "--use-project-rules", "-o", str(out)]
    assert main(args) == 1
    assert "board.kicad_pro" in capsys.readouterr().err
    pcb.with_suffix(".kicad_pro").write_text("{}")
    assert main([*args, "--no-gerbers", "--verify-reviewed-copper"]) == 1
    assert "cannot be combined" in capsys.readouterr().err
    assert not out.exists()


# Issue #10995: the exposed space screen has no defaults, so its four inputs
# are all-or-nothing and a bad value is refused before any output exists.
_EXPOSED_SPACE_ALL = [
    "--exposed-space-reduction",
    "30",
    "--exposed-space-target",
    "2.5",
    "--exposed-space-reduction-source",
    "https://fab.example/tolerances",
    "--exposed-space-target-source",
    "project routing class",
]


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["--exposed-space-reduction", "30"], "space_target_source"),
        (["--exposed-space-target", "2.5"], "space_reduction_pct, target_mm"),
        (
            ["--exposed-space-reduction", "30", "--exposed-space-target-source", "class"],
            "missing target_mm, space_reduction_source",
        ),
        (
            ["--exposed-space-reduction", "0", *_EXPOSED_SPACE_ALL[2:]],
            "space_reduction_pct must be strictly between 0 and 100",
        ),
        (
            ["--exposed-space-reduction", "100", *_EXPOSED_SPACE_ALL[2:]],
            "space_reduction_pct must be strictly between 0 and 100",
        ),
        (
            ["--exposed-space-reduction", "nan", *_EXPOSED_SPACE_ALL[2:]],
            "space_reduction_pct must be finite",
        ),
        (
            [*_EXPOSED_SPACE_ALL[:2], "--exposed-space-target", "0", *_EXPOSED_SPACE_ALL[4:]],
            "target_mm must be positive",
        ),
        (
            [
                *_EXPOSED_SPACE_ALL[:6],
                "--exposed-space-reduction-source",
                "  ",
                *_EXPOSED_SPACE_ALL[6:],
            ],
            "space_reduction_source",
        ),
    ],
)
def test_exposed_space_screen_fails_closed_before_any_output(tmp_path, capsys, flags, expected):
    from kicad_tools.cli.export_cmd import main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    assert main([str(pcb), "-o", str(out), *flags]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: --exposed-space-*: ")
    assert expected in err
    assert not out.exists()


# Issue #11008: the absolute edge allowance is a second model of the same gap.
# It is never combined with the percentage reduction, and it is all-or-nothing.
_EDGE_ALL = [
    "--exposed-space-edge-allowance",
    "0.0254",
    "--exposed-space-edge-interpretation",
    "per_edge",
    "--exposed-space-edge-source",
    "APCB matrix",
]


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([*_EXPOSED_SPACE_ALL[:2], "--exposed-space-edge-allowance", "0.0254"], "never both"),
        ([*_EDGE_ALL, "--exposed-space-reduction", "30"], "never both"),
        (
            ["--exposed-space-edge-allowance", "0.0254"],
            "missing edge_allowance_interpretation, edge_allowance_source",
        ),
        (
            ["--exposed-space-edge-allowance", "0.0254", "--exposed-space-edge-source", "x"],
            "missing edge_allowance_interpretation",
        ),
        (
            ["--exposed-space-edge-source", "x"],
            "missing edge_allowance_mm, edge_allowance_interpretation",
        ),
        (
            [*_EDGE_ALL[:2], "--exposed-space-edge-interpretation", "both", *_EDGE_ALL[4:]],
            "edge_allowance_interpretation must be per_edge or whole_gap",
        ),
        (
            ["--exposed-space-edge-allowance", "0", *_EDGE_ALL[2:]],
            "edge_allowance_mm must be positive",
        ),
        (
            ["--exposed-space-edge-allowance", "nan", *_EDGE_ALL[2:]],
            "edge_allowance_mm must be finite",
        ),
        (
            [*_EDGE_ALL[:4], "--exposed-space-edge-source", "  "],
            "edge_allowance_source",
        ),
        (
            [*_EDGE_ALL, "--exposed-space-target", "2.5"],
            "target_mm and space_target_source together",
        ),
        (
            [*_EDGE_ALL, "--exposed-space-target-source", "class"],
            "target_mm and space_target_source together",
        ),
    ],
)
def test_edge_allowance_fails_closed_before_any_output(tmp_path, capsys, flags, expected):
    from kicad_tools.cli.export_cmd import main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    assert main([str(pcb), "-o", str(out), *flags]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: --exposed-space-*: ")
    assert expected in err
    assert not out.exists()


def test_edge_allowance_without_a_target_needs_the_project_net_classes(
    tmp_path, capsys, monkeypatch
):
    """Nothing to judge against is refused before any output, as for --use-project-rules."""
    from kicad_tools.cli.export_cmd import main
    from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

    monkeypatch.setattr(
        ManufacturingPackage,
        "export",
        lambda package, output_dir, dry_run: ManufacturingResult(output_dir=output_dir),
    )
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    assert main([str(pcb), "-o", str(out), *_EDGE_ALL]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: --exposed-space-*: ")
    assert "net classes" in err and "board.kicad_pro" in err
    assert not out.exists()
    # A .kicad_pro beside the board, or an explicit target, is what it asked for.
    pcb.with_suffix(".kicad_pro").write_text("{}")
    assert main([str(pcb), "-o", str(out), "--dry-run", *_EDGE_ALL]) == 0
    assert (
        main(
            [
                str(pcb),
                "-o",
                str(out),
                "--dry-run",
                *_EDGE_ALL,
                "--exposed-space-target",
                "2.5",
                "--exposed-space-target-source",
                "class",
            ]
        )
        == 0
    )


def test_exposed_space_screen_inputs_reach_the_package(tmp_path, monkeypatch):
    from kicad_tools.export.exposed_space_screen import EdgeAllowance, SpaceReduction
    from kicad_tools.export.manufacturing import ManufacturingPackage, ManufacturingResult

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    seen = []

    def dry_run(package, output_dir, dry_run):
        seen.append(package.config.exposed_space)
        return ManufacturingResult(output_dir=output_dir)

    monkeypatch.setattr(ManufacturingPackage, "export", dry_run)
    assert export_main([str(pcb), "--dry-run"]) == 0
    assert export_main([str(pcb), "--dry-run", *_EXPOSED_SPACE_ALL]) == 0
    pcb.with_suffix(".kicad_pro").write_text("{}")
    assert export_main([str(pcb), "--dry-run", *_EDGE_ALL]) == 0
    assert (
        export_main(
            [
                str(pcb),
                "--dry-run",
                *_EDGE_ALL,
                "--exposed-space-target-source",
                "class",
                "--exposed-space-target",
                "2.5",
            ]
        )
        == 0
    )
    assert seen == [
        None,
        SpaceReduction(30.0, 2.5, "https://fab.example/tolerances", "project routing class"),
        EdgeAllowance(0.0254, "per_edge", "APCB matrix"),
        EdgeAllowance(0.0254, "per_edge", "APCB matrix", 2.5, "class"),
    ]


def test_exposed_space_screen_help_states_the_model():
    from kicad_tools.cli.export_cmd import build_parser
    from kicad_tools.cli.parser import create_parser

    export = _unified_export_subparser(create_parser())
    for parser in (build_parser(), export):
        text = " ".join(a.help or "" for a in parser._actions if a.option_strings)
        assert "exposed_space_screen" in text
        assert "layout target, not an insulation verdict" in text
        assert (
            "project routing target, not creepage, insulation certification or order acceptance"
            in text
        )
        assert "submitted-artwork minimum and track-width tolerances are separate inputs" in text
        assert "All four --exposed-space-* options are required together" in text
        assert "does not run it" in text
        assert "never both" in text
        assert "per_edge" in text and "whole_gap" in text
        assert "larger of its two nets" in text


def test_exposed_space_screen_flags_forward_through_the_unified_cli(tmp_path, monkeypatch):
    """Issue #6895: every ``--exposed-space-*`` value survives ``kct export``."""
    from kicad_tools.cli import main as cli_main
    from kicad_tools.cli.export_cmd import build_parser

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    captured = {}
    monkeypatch.setattr(
        "kicad_tools.cli.export_cmd.main", lambda argv=None: captured.setdefault("argv", argv) and 0
    )
    assert cli_main(["export", str(pcb), *_EXPOSED_SPACE_ALL]) == 0
    ns = build_parser().parse_args(captured["argv"])
    assert ns.exposed_space_reduction_pct == 30.0
    assert ns.exposed_space_target_mm == 2.5
    assert ns.exposed_space_reduction_source == "https://fab.example/tolerances"
    assert ns.exposed_space_target_source == "project routing class"

    captured.clear()
    assert cli_main(["export", str(pcb), "--exposed-space-target", "2.5", *_EDGE_ALL]) == 0
    ns = build_parser().parse_args(captured["argv"])
    assert ns.exposed_space_edge_allowance_mm == 0.0254
    assert ns.exposed_space_edge_interpretation == "per_edge"
    assert ns.exposed_space_edge_source == "APCB matrix"
    assert (ns.exposed_space_reduction_pct, ns.exposed_space_reduction_source) == (None, None)
    assert (ns.exposed_space_target_mm, ns.exposed_space_target_source) == (2.5, None)


# Issue #11035: the two sources are forwarded on ``is not None`` like the figures, so an
# empty string reaches the standalone command instead of being dropped as falsy.
_EXPOSED_SPACE_EMPTY_SOURCE = [
    (
        "--exposed-space-reduction-source",
        "space_reduction_source",
        _EXPOSED_SPACE_ALL[:4] + _EXPOSED_SPACE_ALL[6:],
        "missing space_reduction_pct, target_mm, space_target_source",
    ),
    (
        "--exposed-space-target-source",
        "space_target_source",
        _EXPOSED_SPACE_ALL[:6],
        "missing space_reduction_pct, target_mm, space_reduction_source",
    ),
]


@pytest.mark.parametrize(("flag", "field", "others", "alone"), _EXPOSED_SPACE_EMPTY_SOURCE)
def test_exposed_space_screen_empty_source_is_forwarded(
    tmp_path, monkeypatch, flag, field, others, alone
):
    from kicad_tools.cli import main as cli_main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    captured = {}

    def spy_main(argv=None):
        captured["argv"] = argv
        return 0

    monkeypatch.setattr("kicad_tools.cli.export_cmd.main", spy_main)
    assert cli_main(["export", str(pcb), flag, ""]) == 0
    forwarded = captured["argv"]
    assert flag in forwarded, forwarded
    assert forwarded[forwarded.index(flag) + 1] == ""


@pytest.mark.parametrize(("flag", "field", "others", "alone"), _EXPOSED_SPACE_EMPTY_SOURCE)
def test_exposed_space_screen_empty_source_fails_closed_through_the_unified_cli(
    tmp_path, capsys, flag, field, others, alone
):
    from kicad_tools.cli import main as cli_main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    base = ["export", str(pcb), "-o", str(out), "--dry-run"]

    # Alone: a partial specification is refused, not a standard export with the screen off.
    assert cli_main([*base, flag, ""]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: --exposed-space-*: ")
    assert alone in err

    # With the other three: the empty source itself is named.
    assert cli_main([*base, *others, flag, ""]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error: --exposed-space-*: ")
    assert f"{field} must name where the figure comes from, got ''" in err
    assert not out.exists()


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (
            ["--exposed-space-edge-source", ""],
            "missing edge_allowance_mm, edge_allowance_interpretation",
        ),
        (
            ["--exposed-space-edge-interpretation", ""],
            "missing edge_allowance_mm, edge_allowance_source",
        ),
        (
            [*_EDGE_ALL[:4], "--exposed-space-edge-source", ""],
            "edge_allowance_source must name where the figure comes from",
        ),
        (
            [*_EDGE_ALL[:2], "--exposed-space-edge-interpretation", "", *_EDGE_ALL[4:]],
            "edge_allowance_interpretation must be per_edge or whole_gap",
        ),
    ],
)
def test_unified_export_rejects_empty_edge_allowance_text(tmp_path, capsys, flags, expected):
    from kicad_tools.cli import main as cli_main

    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)")
    output = tmp_path / "manufacturing"
    assert cli_main(["export", str(board), "-o", str(output), "--dry-run", *flags]) == 1
    assert expected in capsys.readouterr().err
    assert not output.exists()


# Issue #11453: the inspection sheet locates its sites on the package's Gerber
# and drill files, so it is refused with --no-gerbers before any output exists.
@pytest.mark.parametrize("flag", ["--plated-hole-inspection", "--plated-slot-inspection"])
def test_plated_hole_inspection_needs_gerbers(tmp_path, capsys, flag):
    from kicad_tools.cli import main as cli_main
    from kicad_tools.cli.export_cmd import main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    assert main([str(pcb), flag, "--no-gerbers", "-o", str(out)]) == 1
    assert "cannot be combined" in capsys.readouterr().err
    assert not out.exists()
    assert cli_main(["export", str(pcb), flag, "--no-gerbers", "-o", str(out)]) == 1
    assert "cannot be combined" in capsys.readouterr().err
    assert not out.exists()


def test_plated_hole_inspection_dry_run_lists_the_sheet_only_when_asked(tmp_path, capsys):
    from kicad_tools.cli.export_cmd import build_parser, main

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    out = tmp_path / "out"
    assert main([str(pcb), "--dry-run", "--plated-hole-inspection", "-o", str(out)]) == 0
    console = capsys.readouterr().out
    assert "plated_hole_inspection.csv" in console
    assert not out.exists()
    assert main([str(pcb), "--dry-run", "-o", str(out)]) == 0
    assert "plated_hole_inspection.csv" not in capsys.readouterr().out
    assert build_parser().get_default("plated_hole_inspection") is False


def test_plated_hole_inspection_reaches_the_package_config(tmp_path, monkeypatch):
    from kicad_tools.cli.export_cmd import build_manufacturing_config

    config = build_manufacturing_config(output_dir=tmp_path / "out", plated_hole_inspection=True)
    assert config.plated_hole_inspection is True
    assert build_manufacturing_config(output_dir=tmp_path / "out").plated_hole_inspection is False
