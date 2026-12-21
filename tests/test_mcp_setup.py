"""Tests for the MCP setup command."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from kicad_tools.cli.commands import mcp as mcp_cmd
from kicad_tools.cli.commands.mcp import (
    _find_kct_command,
    _find_project_root,
)
from kicad_tools.cli.parser import create_parser


def _make_env(root: Path, *, shebang: str | None = None) -> Path:
    """A stand-in environment: ``bin/python`` plus a ``bin/kct`` console script.

    The script's shebang names that ``python`` unless ``shebang`` replaces the
    first line.  Returns the interpreter path.
    """
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text("")
    python.chmod(0o755)
    script = bin_dir / "kct"
    script.write_text(f"{shebang or f'#!{python}'}\nfrom kicad_tools.cli import main\n")
    script.chmod(0o755)
    return python


def _fake_install(monkeypatch, site_packages: Path) -> None:
    """Make the resolver believe it runs from ``site_packages/kicad_tools``."""
    module = site_packages / "kicad_tools" / "cli" / "commands" / "mcp.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    monkeypatch.setattr(mcp_cmd, "__file__", str(module))


CONSUMER_PYPROJECT = """\
[project]
name = "consumer"
version = "0.1.0"
dependencies = ["kicad-tools==0.35.1"]
"""

SITE = Path("lib") / "python3.12" / "site-packages"
FAKE_UV = "/usr/local/bin/uv"


def _only_uv_on_path(cmd: str) -> str | None:
    return FAKE_UV if cmd == "uv" else None


class TestFindProjectRoot:
    """Tests for _find_project_root."""

    def test_finds_project_root(self):
        """Should find the kicad-tools project root."""
        root = _find_project_root()
        assert root is not None
        assert (root / "pyproject.toml").exists()

    def test_project_root_contains_kicad_tools(self):
        """Project root pyproject.toml should mention kicad-tools."""
        root = _find_project_root()
        assert root is not None
        content = (root / "pyproject.toml").read_text()
        assert "kicad-tools" in content or "kicad_tools" in content

    @pytest.mark.parametrize(
        "site_packages",
        [
            Path("pinned") / SITE,  # a second environment inside the project
            Path(".venv") / SITE,  # the project's own environment
            Path("src"),  # a vendored copy in a src layout
        ],
        ids=["pinned-env", "project-env", "vendored-src"],
    )
    def test_wheel_beneath_a_consumer_pyproject_is_not_a_checkout(
        self, tmp_path, monkeypatch, site_packages
    ):
        """A pyproject that only depends on kicad-tools is not its source checkout."""
        consumer = tmp_path / "consumer"
        consumer.mkdir()
        (consumer / "pyproject.toml").write_text(CONSUMER_PYPROJECT)
        _fake_install(monkeypatch, consumer / site_packages)

        assert _find_project_root() is None

    def test_wheel_inside_a_kicad_tools_checkout_is_not_a_checkout(self, tmp_path, monkeypatch):
        """A wheel environment kept inside the checkout does not run from its source."""
        checkout = tmp_path / "kicad-tools"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_text('[project]\nname = "kicad-tools"\n')
        _fake_install(monkeypatch, checkout / "wheel-env" / SITE)

        assert _find_project_root() is None

    @pytest.mark.parametrize("name", ["kicad-tools", "kicad_tools", "KiCad.Tools"])
    def test_source_checkout_is_found_by_its_project_name(self, tmp_path, monkeypatch, name):
        """``<root>/src/kicad_tools`` beside the kicad-tools pyproject is a checkout."""
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
        _fake_install(monkeypatch, checkout / "src")

        assert _find_project_root() == checkout

    def test_unparseable_pyproject_is_not_a_checkout(self, tmp_path, monkeypatch):
        """A pyproject that cannot be parsed establishes nothing."""
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_text('name = "kicad-tools\n[project')
        _fake_install(monkeypatch, checkout / "src")

        assert _find_project_root() is None


class TestFindKctCommand:
    """Tests for _find_kct_command."""

    def test_returns_command_and_args(self):
        """Should return a (command, args) tuple."""
        command, args = _find_kct_command()
        assert isinstance(command, str)
        assert isinstance(args, list)
        assert len(command) > 0
        assert len(args) > 0

    def test_uv_preferred_for_dev_installs(self, monkeypatch):
        """If uv is available and in a project, prefer uv run."""

        def mock_which(cmd):
            if cmd == "uv":
                return "/usr/local/bin/uv"
            if cmd == "kct":
                return "/usr/local/bin/kct"
            return None

        root = _find_project_root()
        assert root is not None
        # The checkout's own uv environment, whichever environment runs the tests.
        monkeypatch.setattr(sys, "prefix", str(root / ".venv"))

        with patch("shutil.which", side_effect=mock_which):
            command, args = _find_kct_command()
            assert command == "/usr/local/bin/uv"
            assert args == ["run", "--project", str(root), "kct", "mcp", "serve"]

    def test_checkout_run_from_another_environment_does_not_register_uv(
        self, tmp_path, monkeypatch
    ):
        """An editable install elsewhere registers that environment, not ``uv run``.

        ``uv run --project <checkout>`` launches ``<checkout>/.venv``, which is
        not the environment running setup.
        """
        assert _find_project_root() is not None
        python = _make_env(tmp_path / "other-env")
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "other-env"))
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(mcp_cmd.shutil, "which", _only_uv_on_path)

        command, args = _find_kct_command()

        assert command == str(python.parent / "kct")
        assert args == ["mcp", "serve"]

    def test_wheel_beneath_a_consumer_project_registers_its_own_environment(
        self, tmp_path, monkeypatch
    ):
        """A wheel in ``consumer/pinned`` is not launched through ``consumer``'s uv project.

        ``uv run --project consumer kct mcp serve`` would start
        ``consumer/.venv/bin/kct``: another installation (issue #11778).
        """
        consumer = tmp_path / "consumer"
        consumer.mkdir()
        (consumer / "pyproject.toml").write_text(CONSUMER_PYPROJECT)
        _make_env(consumer / ".venv")
        python = _make_env(consumer / "pinned")
        _fake_install(monkeypatch, consumer / "pinned" / SITE)
        monkeypatch.setattr(sys, "prefix", str(consumer / "pinned"))
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(mcp_cmd.shutil, "which", _only_uv_on_path)

        command, args = _find_kct_command()

        assert command == str(consumer / "pinned" / "bin" / "kct")
        assert args == ["mcp", "serve"]

    def test_wheel_install_registers_its_own_console_script(self, tmp_path, monkeypatch):
        """A wheel install registers the kct beside its interpreter, not the first on PATH."""
        python_a = _make_env(tmp_path / "env-a")
        python_b = _make_env(tmp_path / "env-b")
        _fake_install(monkeypatch, tmp_path / "env-a" / SITE)
        monkeypatch.setattr(sys, "executable", str(python_a))
        monkeypatch.setattr(
            mcp_cmd.shutil,
            "which",
            lambda cmd: str(python_b.parent / "kct") if cmd == "kct" else None,
        )

        command, args = _find_kct_command()

        assert command == str(python_a.parent / "kct")
        assert args == ["mcp", "serve"]

    def test_kct_linked_beside_the_interpreter_is_not_registered(self, tmp_path, monkeypatch):
        """A ``uv tool`` shim beside a ``pip install --user`` interpreter is another install.

        The running installation is the user-site one (its script lives in
        ``user-base/bin``); ``prefix/bin/kct`` links to the tool environment,
        whose shebang selects that environment's Python (issue #11778).
        """
        python = _make_env(tmp_path / "prefix")
        (python.parent / "kct").unlink()
        _make_env(tmp_path / "user-base", shebang=f"#!{python}")
        tool_python = _make_env(tmp_path / "tool-envs" / "kicad-tools")
        (python.parent / "kct").symlink_to(tool_python.parent / "kct")
        _fake_install(monkeypatch, tmp_path / "user-base" / SITE)
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(
            mcp_cmd.shutil,
            "which",
            lambda cmd: str(tmp_path / "user-base" / "bin" / "kct") if cmd == "kct" else None,
        )

        command, args = _find_kct_command()

        assert command == str(python)
        assert args == ["-m", "kicad_tools.mcp.server"]

    @pytest.mark.parametrize(
        "first_line",
        [
            "#!/opt/other-env/bin/python",  # another environment's interpreter
            "#!/usr/bin/env python3",  # whatever PATH holds when the client starts it
            "#!{python} -s",  # interpreter options change what it imports
            "#!/bin/sh",  # a wrapper, not an installer-written launcher
            "MZ",  # no shebang at all
        ],
        ids=["other-env", "env-python", "options", "sh-wrapper", "no-shebang"],
    )
    def test_unverifiable_console_script_falls_back_to_module(
        self, tmp_path, monkeypatch, first_line
    ):
        """A ``kct`` that cannot be shown to launch the running interpreter is not used."""
        python = _make_env(tmp_path / "env-a")
        (python.parent / "kct").write_text(f"{first_line.format(python=python)}\nexec other\n")
        _fake_install(monkeypatch, tmp_path / "env-a" / SITE)
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: None)

        command, args = _find_kct_command()

        assert command == str(python)
        assert args == ["-m", "kicad_tools.mcp.server"]

    def test_base_interpreter_script_is_not_the_virtualenv(self, tmp_path, monkeypatch):
        """The same binary reached from another directory is another environment.

        A virtual environment's ``python`` links to the base interpreter; a
        script whose shebang names the base interpreter starts the base
        environment, not the virtual one running setup.
        """
        base_python = _make_env(tmp_path / "base")
        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").symlink_to(base_python)
        script = venv_bin / "kct"
        script.write_text(f"#!{base_python}\n")
        script.chmod(0o755)
        _fake_install(monkeypatch, tmp_path / "venv" / SITE)
        monkeypatch.setattr(sys, "executable", str(venv_bin / "python"))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: None)

        command, args = _find_kct_command()

        assert command == str(venv_bin / "python")
        assert args == ["-m", "kicad_tools.mcp.server"]

    def test_console_script_matches_an_alias_of_the_interpreter(self, tmp_path, monkeypatch):
        """``python3`` and ``python`` of one environment are the same interpreter."""
        python = _make_env(tmp_path / "env-a")
        (python.parent / "python3").symlink_to("python")
        _fake_install(monkeypatch, tmp_path / "env-a" / SITE)
        monkeypatch.setattr(sys, "executable", str(python.parent / "python3"))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: None)

        command, args = _find_kct_command()

        assert command == str(python.parent / "kct")
        assert args == ["mcp", "serve"]

    def test_console_script_with_sh_trampoline_shebang(self, tmp_path, monkeypatch):
        """pip and uv write a ``/bin/sh`` trampoline when the path has spaces."""
        root = tmp_path / "Application Support" / "env-a"
        python = _make_env(root)
        trampoline = "\n".join(
            ["#!/bin/sh", f"'''exec' '{python}' \"$0\" \"$@\"", "' '''", "import sys", ""]
        )
        (python.parent / "kct").write_text(trampoline)
        _fake_install(monkeypatch, root / SITE)
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: None)

        command, args = _find_kct_command()

        assert command == str(python.parent / "kct")
        assert args == ["mcp", "serve"]

    def test_windows_launcher_falls_back_to_module(self, tmp_path, monkeypatch):
        """A ``kct.exe`` launcher carries no readable shebang, so ``python -m`` is used."""
        scripts = tmp_path / "Scripts"
        scripts.mkdir()
        for name in ("kct.exe", "python.exe"):
            (scripts / name).write_bytes(b"MZ")
            (scripts / name).chmod(0o755)
        _fake_install(monkeypatch, tmp_path / "Lib" / "site-packages")
        monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: None)

        command, args = _find_kct_command()

        assert command == str(scripts / "python.exe")
        assert args == ["-m", "kicad_tools.mcp.server"]

    @pytest.mark.parametrize("path_kct", ["/usr/local/bin/kct", "/some/project/.venv/bin/kct"])
    def test_kct_on_path_is_not_registered(self, tmp_path, monkeypatch, path_kct):
        """A kct that is not the running installation's launcher is never registered."""
        python = tmp_path / "env-a" / "bin" / "python"
        python.parent.mkdir(parents=True)
        _fake_install(monkeypatch, tmp_path / "env-a" / SITE)
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: path_kct if cmd == "kct" else None)

        command, args = _find_kct_command()

        assert command == str(python)
        assert args == ["-m", "kicad_tools.mcp.server"]

    def test_python_module_fallback(self, tmp_path, monkeypatch):
        """If neither kct nor uv is available, fall back to python -m."""
        python = tmp_path / "env-a" / "bin" / "python"
        python.parent.mkdir(parents=True)
        _fake_install(monkeypatch, tmp_path / "env-a" / SITE)
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(mcp_cmd.shutil, "which", lambda cmd: None)

        command, args = _find_kct_command()

        assert command == str(python)
        assert args == ["-m", "kicad_tools.mcp.server"]


# ---------------------------------------------------------------------------
# Claude Code (issue #6418): ~/.claude.json, never ~/.claude/mcp.json
# ---------------------------------------------------------------------------
#
# No test may reach a real ``claude`` binary or a real home directory: the
# ``claude_home`` fixture points HOME / CLAUDE_CONFIG_DIR at tmp_path and
# ``shutil.which("claude")`` resolves to nothing unless a test installs the
# ``FakeClaude`` stand-in, which replaces ``subprocess.run``.

KCT = "/opt/kct/bin/kct"
ENTRY = {"type": "stdio", "command": KCT, "args": ["mcp", "serve"], "env": {}}
FAKE_CLAUDE = "/fake/bin/claude"


@pytest.fixture
def claude_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(mcp_cmd, "_find_kct_command", lambda: (KCT, ["mcp", "serve"]))
    monkeypatch.setattr(
        mcp_cmd.shutil, "which", lambda name: None if name == "claude" else f"/usr/bin/{name}"
    )

    def no_subprocess(*args, **kwargs):  # pragma: no cover - guard only
        raise AssertionError(f"unexpected subprocess call: {args}")

    monkeypatch.setattr(mcp_cmd.subprocess, "run", no_subprocess)
    monkeypatch.chdir(tmp_path)
    return home


class FakeClaude:
    """Stand-in for the ``claude`` CLI: edits ``.claude.json`` like the real one."""

    def __init__(self, monkeypatch, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        monkeypatch.setattr(
            mcp_cmd.shutil,
            "which",
            lambda name: FAKE_CLAUDE if name == "claude" else f"/usr/bin/{name}",
        )
        monkeypatch.setattr(mcp_cmd.subprocess, "run", self.run)

    def run(self, argv, **kwargs):
        assert argv[0] == FAKE_CLAUDE
        assert kwargs.get("timeout"), "claude calls must be time-bounded"
        self.calls.append(list(argv[1:]))
        verb = argv[2]
        if verb == self.fail_on:
            return subprocess.CompletedProcess(argv, 1, "", f"{verb} broke")
        env = kwargs["env"]
        base = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else Path(env["HOME"])
        path = base / ".claude.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        servers = data.setdefault("mcpServers", {})
        name = argv[5]
        if verb == "remove":
            servers.pop(name)
        elif verb == "add-json":
            if name in servers:
                return subprocess.CompletedProcess(argv, 1, "", "already exists")
            servers[name] = json.loads(argv[6])
        path.write_text(json.dumps(data))
        return subprocess.CompletedProcess(argv, 0, "", "")

    @property
    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls]


def _setup(argv, capsys):
    rc = mcp_cmd.run_mcp_command(create_parser().parse_args(["mcp", "setup", *argv]))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _setup_json(argv, capsys):
    rc, out, err = _setup([*argv, "--format", "json"], capsys)
    return rc, json.loads(out), err


class TestClaudeCodePaths:
    def test_user_path_defaults_to_home_claude_json(self, claude_home):
        assert mcp_cmd._get_claude_code_user_config_path() == claude_home / ".claude.json"

    def test_user_path_honours_claude_config_dir(self, claude_home, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
        assert mcp_cmd._get_claude_code_user_config_path() == tmp_path / "cfg" / ".claude.json"

    def test_project_path_is_cwd_mcp_json(self, claude_home, tmp_path):
        assert mcp_cmd._get_claude_code_project_config_path() == tmp_path / ".mcp.json"


class TestClaudeCodeJsonMerge:
    def test_ac1_fresh_home_writes_claude_json(self, claude_home, capsys):
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        data = json.loads((claude_home / ".claude.json").read_text())
        assert data == {"mcpServers": {"kicad-tools": ENTRY}}
        assert not (claude_home / ".claude" / "mcp.json").exists()
        assert payload["method"] == "json-merge"
        assert payload["written"] is True
        assert payload["config_path"] == str(claude_home / ".claude.json")
        assert payload["server"] == ENTRY

    def test_ac2_claude_config_dir(self, claude_home, tmp_path, monkeypatch, capsys):
        cfg = tmp_path / "cfg"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert json.loads((cfg / ".claude.json").read_text())["mcpServers"]["kicad-tools"] == ENTRY
        assert not (claude_home / ".claude.json").exists()

    def test_ac3_other_keys_preserved(self, claude_home, capsys):
        before = {
            "numStartups": 7,
            "oauthAccount": {"emailAddress": "x@example.com"},
            "projects": {"/x": {"mcpServers": {"p": {"command": "y"}}, "allowedTools": []}},
            "mcpServers": {"other": {"type": "stdio", "command": "foo", "args": [], "env": {}}},
            "unicode": "Ωmega",
        }
        path = claude_home / ".claude.json"
        path.write_text(json.dumps(before))
        path.chmod(0o600)
        rc, _, _ = _setup_json([], capsys)
        assert rc == 0
        after = json.loads(path.read_text())
        assert after["mcpServers"].pop("kicad-tools") == ENTRY
        assert after == before
        assert path.stat().st_mode & 0o777 == 0o600

    def test_replaces_stale_entry_only(self, claude_home, capsys):
        path = claude_home / ".claude.json"
        path.write_text(json.dumps({"mcpServers": {"kicad-tools": {"command": "old"}, "o": {}}}))
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["replaced"] is True
        assert json.loads(path.read_text())["mcpServers"] == {"kicad-tools": ENTRY, "o": {}}

    @pytest.mark.parametrize(
        "text", ['{"projects": {', "[1, 2]", '"str"', '{"mcpServers": []}', ""]
    )
    @pytest.mark.parametrize("as_json", [True, False])
    def test_ac4_unparseable_config_is_never_clobbered(self, claude_home, capsys, text, as_json):
        path = claude_home / ".claude.json"
        path.write_text(text)
        before = path.read_bytes()
        argv = ["--format", "json"] if as_json else []
        rc, out, err = _setup(argv, capsys)
        assert rc != 0
        assert path.read_bytes() == before
        if as_json:
            payload = json.loads(out)
            assert payload["success"] is False
            assert payload["written"] is False
            assert str(path) in payload["error"]
        else:
            assert str(path) in err

    def test_ac4_cli_never_runs_against_unparseable_config(self, claude_home, monkeypatch, capsys):
        fake = FakeClaude(monkeypatch)
        path = claude_home / ".claude.json"
        path.write_text("{oops")
        rc, _, _ = _setup([], capsys)
        assert rc == 1
        assert fake.calls == []
        assert path.read_text() == "{oops"

    def test_ac6_idempotent(self, claude_home, monkeypatch, capsys):
        assert _setup_json([], capsys)[0] == 0
        path = claude_home / ".claude.json"
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns

        def no_write(*a, **k):
            raise AssertionError("second run must not write")

        monkeypatch.setattr(mcp_cmd, "_write_atomic", no_write)
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["written"] is False
        assert payload["unchanged"] is True
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime
        rc, out, _ = _setup([], capsys)
        assert rc == 0
        assert "Already configured" in out


class TestClaudeCodeCli:
    def test_ac5_cli_first_fresh(self, claude_home, monkeypatch, capsys):
        fake = FakeClaude(monkeypatch)
        monkeypatch.setattr(
            mcp_cmd, "_merge_mcp_server", lambda *a: pytest.fail("must not hand-edit")
        )
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert fake.calls == [
            ["mcp", "add-json", "--scope", "user", "kicad-tools", json.dumps(ENTRY)]
        ]
        assert payload["method"] == "claude-cli"
        assert payload["written"] is True
        assert payload["cli_error"] is None
        data = json.loads((claude_home / ".claude.json").read_text())
        assert data["mcpServers"]["kicad-tools"] == ENTRY

    def test_ac5_removes_differing_entry_first(self, claude_home, monkeypatch, capsys):
        path = claude_home / ".claude.json"
        path.write_text(json.dumps({"mcpServers": {"kicad-tools": {"command": "old"}}}))
        fake = FakeClaude(monkeypatch)
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert fake.verbs == ["remove", "add-json"]
        assert fake.calls[0] == ["mcp", "remove", "--scope", "user", "kicad-tools"]
        assert payload["replaced"] is True
        assert payload["method"] == "claude-cli"

    def test_ac5_cli_passes_environment(self, claude_home, tmp_path, monkeypatch, capsys):
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
        FakeClaude(monkeypatch)
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["method"] == "claude-cli"
        assert json.loads((cfg / ".claude.json").read_text())["mcpServers"]["kicad-tools"] == ENTRY

    def test_ac6_idempotent_via_cli(self, claude_home, monkeypatch, capsys):
        fake = FakeClaude(monkeypatch)
        assert _setup_json([], capsys)[0] == 0
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert fake.verbs == ["add-json"]  # the second run made no call at all
        assert payload["written"] is False
        assert payload["unchanged"] is True

    @pytest.mark.parametrize("fail_on", ["add-json", "remove"])
    def test_ac7_cli_failure_falls_back(self, claude_home, monkeypatch, capsys, fail_on):
        path = claude_home / ".claude.json"
        path.write_text(json.dumps({"keep": 1, "mcpServers": {"kicad-tools": {"command": "o"}}}))
        FakeClaude(monkeypatch, fail_on=fail_on)
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["method"] == "json-merge"
        assert payload["written"] is True
        assert fail_on in payload["cli_error"]
        data = json.loads(path.read_text())
        assert data == {"keep": 1, "mcpServers": {"kicad-tools": ENTRY}}

    def test_ac7_cli_timeout_falls_back(self, claude_home, monkeypatch, capsys):
        FakeClaude(monkeypatch)

        def hang(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        monkeypatch.setattr(mcp_cmd.subprocess, "run", hang)
        rc, out, _ = _setup([], capsys)
        assert rc == 0
        assert "Fell back" in out
        data = json.loads((claude_home / ".claude.json").read_text())
        assert data["mcpServers"]["kicad-tools"] == ENTRY

    def test_cli_success_without_entry_falls_back(self, claude_home, monkeypatch, capsys):
        FakeClaude(monkeypatch)
        monkeypatch.setattr(
            mcp_cmd.subprocess,
            "run",
            lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
        )
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["method"] == "json-merge"
        assert "lacks the entry" in payload["cli_error"]
        data = json.loads((claude_home / ".claude.json").read_text())
        assert data["mcpServers"]["kicad-tools"] == ENTRY


class TestClaudeCodeLegacyAndDryRun:
    def _write_legacy(self, home: Path) -> Path:
        legacy = home / ".claude" / "mcp.json"
        legacy.parent.mkdir()
        legacy.write_text(json.dumps({"mcpServers": {"kicad-tools": {"command": "x"}}}))
        return legacy

    def test_ac8_legacy_warning_json(self, claude_home, capsys):
        legacy = self._write_legacy(claude_home)
        before = legacy.read_bytes()
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["legacy_config"] == str(legacy)
        assert legacy.read_bytes() == before

    def test_ac8_legacy_warning_text(self, claude_home, capsys):
        legacy = self._write_legacy(claude_home)
        rc, out, _ = _setup([], capsys)
        assert rc == 0
        assert str(legacy) in out
        assert "never reads" in out
        assert legacy.exists()

    def test_no_legacy_warning_without_entry(self, claude_home, capsys):
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["legacy_config"] is None

    @pytest.mark.parametrize("cli", [True, False])
    def test_ac9_dry_run(self, claude_home, monkeypatch, capsys, cli):
        if cli:
            fake = FakeClaude(monkeypatch)
        rc, payload, _ = _setup_json(["--dry-run"], capsys)
        assert rc == 0
        assert payload["dry_run"] is True
        assert payload["written"] is False
        assert payload["config_path"] == str(claude_home / ".claude.json")
        assert payload["method"] == ("claude-cli" if cli else "json-merge")
        assert not (claude_home / ".claude.json").exists()
        rc, out, _ = _setup(["--dry-run"], capsys)
        assert rc == 0
        assert str(claude_home / ".claude.json") in out
        assert "Method: " + ("claude-cli" if cli else "json-merge") in out
        assert "Dry run" in out
        if cli:
            assert fake.calls == []


class TestClaudeCodeProjectScope:
    def test_project_scope_writes_mcp_json(self, claude_home, tmp_path, monkeypatch, capsys):
        fake = FakeClaude(monkeypatch)  # the CLI is not used for project scope
        existing = {"mcpServers": {"other": {"command": "z"}}}
        (tmp_path / ".mcp.json").write_text(json.dumps(existing))
        rc, payload, _ = _setup_json(["--scope", "project"], capsys)
        assert rc == 0
        assert payload["scope"] == "project"
        assert payload["method"] == "json-merge"
        assert payload["config_path"] == str(tmp_path / ".mcp.json")
        data = json.loads((tmp_path / ".mcp.json").read_text())
        assert data["mcpServers"] == {"other": {"command": "z"}, "kicad-tools": ENTRY}
        assert fake.calls == []
        assert not (claude_home / ".claude.json").exists()

    @pytest.mark.parametrize("client", ["claude-desktop", "codex", "opencode"])
    def test_scope_rejected_for_other_clients(self, claude_home, capsys, client):
        rc, _, err = _setup(["--client", client, "--scope", "user", "--dry-run"], capsys)
        assert rc == 2
        assert "--scope only applies" in err


class TestClaudeDesktopNoClobber:
    def test_unparseable_desktop_config_is_left_alone(self, claude_home, monkeypatch, capsys):
        target = claude_home / "claude_desktop_config.json"
        target.write_text("{broken")
        monkeypatch.setattr(mcp_cmd, "_get_claude_desktop_config_path", lambda: target)
        rc, _, err = _setup(["--client", "claude-desktop"], capsys)
        assert rc == 1
        assert str(target) in err
        assert target.read_text() == "{broken"

    def test_desktop_merge_keeps_other_keys(self, claude_home, monkeypatch, capsys):
        target = claude_home / "claude_desktop_config.json"
        target.write_text(json.dumps({"globalShortcut": "x", "mcpServers": {"o": {}}}))
        monkeypatch.setattr(mcp_cmd, "_get_claude_desktop_config_path", lambda: target)
        rc, _, _ = _setup(["--client", "claude-desktop"], capsys)
        assert rc == 0
        data = json.loads(target.read_text())
        assert data["globalShortcut"] == "x"
        assert set(data["mcpServers"]) == {"o", "kicad-tools"}
        assert "type" not in data["mcpServers"]["kicad-tools"]


class TestSymlinkedConfigs:
    """A symlinked config is updated through the link, not replaced by a file."""

    def _link(self, home: Path, name: str, initial: dict) -> tuple[Path, Path]:
        dot = home / "dotfiles"
        dot.mkdir()
        target = dot / name.lstrip(".")
        target.write_text(json.dumps(initial))
        target.chmod(0o600)
        link = home / name
        link.symlink_to(target)
        return link, target

    def test_claude_code_json_merge_follows_symlink(self, claude_home, capsys):
        link, target = self._link(
            claude_home, ".claude.json", {"numStartups": 3, "mcpServers": {"x": {}}}
        )
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 0
        assert payload["method"] == "json-merge"
        assert link.is_symlink()
        assert link.resolve() == target.resolve()
        data = json.loads(target.read_text())
        assert data == {"numStartups": 3, "mcpServers": {"x": {}, "kicad-tools": ENTRY}}
        assert target.stat().st_mode & 0o777 == 0o600
        # No stray temp files beside the link or the target.
        assert sorted(p.name for p in target.parent.iterdir()) == [target.name]

    def test_claude_desktop_follows_symlink(self, claude_home, monkeypatch, capsys):
        link, target = self._link(
            claude_home, "claude_desktop_config.json", {"globalShortcut": "x"}
        )
        monkeypatch.setattr(mcp_cmd, "_get_claude_desktop_config_path", lambda: link)
        rc, _, _ = _setup(["--client", "claude-desktop"], capsys)
        assert rc == 0
        assert link.is_symlink()
        assert link.resolve() == target.resolve()
        data = json.loads(target.read_text())
        assert data["globalShortcut"] == "x"
        assert "kicad-tools" in data["mcpServers"]


class TestClaudeCodeRemovedThenFailed:
    """``remove`` succeeded, ``add-json`` and the fallback merge both failed."""

    def test_error_says_entry_was_removed_and_how_to_restore(
        self, claude_home, monkeypatch, capsys
    ):
        old = {"command": "old", "args": ["it's"]}
        path = claude_home / ".claude.json"
        path.write_text(json.dumps({"mcpServers": {"kicad-tools": old}}))
        FakeClaude(monkeypatch, fail_on="add-json")

        def broken_merge(*a):
            raise OSError("disk full")

        monkeypatch.setattr(mcp_cmd, "_merge_mcp_server", broken_merge)
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 1
        assert "disk full" in payload["error"]
        assert "already removed by `claude mcp remove`" in payload["error"]
        restore = payload["error"].split("restore it with: ", 1)[1]
        argv = shlex.split(restore)
        assert argv[:5] == ["claude", "mcp", "add-json", "--scope", "user"]
        assert argv[5] == "kicad-tools"
        assert json.loads(argv[6]) == old

    def test_no_removed_note_when_remove_failed(self, claude_home, monkeypatch, capsys):
        path = claude_home / ".claude.json"
        path.write_text(json.dumps({"mcpServers": {"kicad-tools": {"command": "o"}}}))
        FakeClaude(monkeypatch, fail_on="remove")
        monkeypatch.setattr(
            mcp_cmd, "_merge_mcp_server", lambda *a: (_ for _ in ()).throw(OSError("nope"))
        )
        rc, payload, _ = _setup_json([], capsys)
        assert rc == 1
        assert "claude mcp remove" not in payload["error"]
