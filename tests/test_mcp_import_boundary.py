"""``kicad_tools.mcp`` is not a dependency of the core ``kct`` commands (issue #11885).

The MCP server is scheduled for removal (#11884, #11886). The first step is
that nothing outside ``kicad_tools/mcp`` and the ``kct mcp`` command needs the
package: ``kct route-auto``, ``kct screenshot`` and ``kicad_tools.report`` used
to import their implementation from ``kicad_tools.mcp.tools`` and so loaded the
server module on every call.

Two guards, because each catches what the other misses:

* a static scan of every module under ``src/kicad_tools`` for a real import
  (``import`` / ``from ... import``, plus ``importlib.import_module`` and
  ``__import__`` with a constant name) of ``kicad_tools.mcp`` -- this catches
  an import on a code path the runtime check never takes. Prose mentions in
  docstrings and strings are not imports and are ignored;
* a runtime check that runs each entry point in a child interpreter where
  ``kicad_tools.mcp`` cannot be imported at all, so a lazy import on the
  exercised path fails loudly instead of quietly loading the server. The
  child is used for the same reason as in ``tests/test_jsonschema_mcp_extra.py``:
  the pytest process already holds ``kicad_tools.mcp`` in ``sys.modules``.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO_ROOT / "src" / "kicad_tools"
ROUTE_AUTO_BOARD = REPO_ROOT / "tests" / "fixtures" / "routing-diagnostic.kicad_pcb"
ROUTE_AUTO_NET = "NET1"

MCP_PACKAGE = "kicad_tools.mcp"

# The server itself, and the one ``kct`` command that serves it.
MCP_SERVER_PACKAGE = "mcp"
KCT_MCP_COMMAND = "cli/commands/mcp.py"

_MCP_BLOCKER_PRELUDE = textwrap.dedent(
    """
    import sys

    class _McpBlocker:
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "kicad_tools.mcp" or fullname.startswith("kicad_tools.mcp."):
                raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
            return None

    sys.meta_path.insert(0, _McpBlocker())

    def loaded_mcp_modules():
        return sorted(
            name
            for name in sys.modules
            if name == "kicad_tools.mcp" or name.startswith("kicad_tools.mcp.")
        )
    """
)


# ---------------------------------------------------------------------------
# Static scan: no core module imports kicad_tools.mcp
# ---------------------------------------------------------------------------


def _core_modules() -> Iterator[tuple[str, Path]]:
    """Yield ``(path relative to the package root, file)`` for every core module."""
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        rel = path.relative_to(PACKAGE_ROOT).as_posix()
        if rel == KCT_MCP_COMMAND or rel.startswith(f"{MCP_SERVER_PACKAGE}/"):
            continue
        yield rel, path


def _is_mcp(module: str | None) -> bool:
    return module is not None and (module == MCP_PACKAGE or module.startswith(f"{MCP_PACKAGE}."))


def _mcp_imports(rel: str, source: str) -> list[int]:
    """Line numbers of the imports in *source* that resolve into ``kicad_tools.mcp``."""
    parts = rel[: -len(".py")].split("/")
    is_package = parts[-1] == "__init__"
    if is_package:
        parts.pop()
    module = ".".join(["kicad_tools", *parts])
    package = module.split(".") if is_package else module.split(".")[:-1]

    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(_is_mcp(alias.name) for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                target = node.module or ""
            else:
                base = package[: len(package) - (node.level - 1)]
                target = ".".join([*base, *([node.module] if node.module else [])])
            if _is_mcp(target) or any(_is_mcp(f"{target}.{alias.name}") for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else func.id
                if isinstance(func, ast.Name)
                else None
            )
            arg = node.args[0] if node.args else None
            if (
                name in ("import_module", "__import__")
                and isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and _is_mcp(arg.value)
            ):
                lines.append(node.lineno)
    return lines


def test_core_modules_never_import_kicad_tools_mcp():
    offenders = {
        f"{rel}:{lineno}": path
        for rel, path in _core_modules()
        for lineno in _mcp_imports(rel, path.read_text())
    }
    assert offenders == {}, (
        "core modules import kicad_tools.mcp; move the shared code out of the "
        f"package instead (issue #11885): {sorted(offenders)}"
    )


def test_scan_covers_the_package_and_exempts_only_the_server():
    scanned = [rel for rel, _ in _core_modules()]
    assert "cli/commands/routing.py" in scanned
    assert "cli/screenshot_cmd.py" in scanned
    assert "report/figures.py" in scanned
    assert KCT_MCP_COMMAND not in scanned
    assert not any(rel.startswith(f"{MCP_SERVER_PACKAGE}/") for rel in scanned)
    assert (PACKAGE_ROOT / KCT_MCP_COMMAND).is_file()
    assert (PACKAGE_ROOT / MCP_SERVER_PACKAGE / "__init__.py").is_file()


def test_the_kct_mcp_command_really_imports_the_server():
    """The exemption is live: the command it names is the server's own entry point."""
    command = (PACKAGE_ROOT / KCT_MCP_COMMAND).read_text()
    assert _mcp_imports(KCT_MCP_COMMAND, command), (
        f"{KCT_MCP_COMMAND} no longer imports {MCP_PACKAGE}; drop the exemption"
    )


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("cli/x.py", "import kicad_tools.mcp"),
        ("cli/x.py", "from kicad_tools.mcp import MCPServer"),
        ("cli/x.py", "from kicad_tools.mcp.tools.routing import route_net_auto"),
        ("cli/x.py", "from kicad_tools import mcp"),
        ("cli/commands/x.py", "from ...mcp.tools.routing import route_net_auto"),
        ("cli/commands/x.py", "from ...mcp.types import NetRoutingStatus"),
        ("x.py", "from . import mcp"),
        ("cli/__init__.py", "from .. import mcp"),
        ("cli/__init__.py", "from ..mcp import MCPServer"),
        ("cli/x.py", "import importlib\nimportlib.import_module('kicad_tools.mcp.server')"),
        ("cli/x.py", "__import__('kicad_tools.mcp.server')"),
    ],
)
def test_scan_flags_every_import_spelling(rel, source):
    assert _mcp_imports(rel, source), (rel, source)


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        (
            "router/x.py",
            '"""Mirrors ``kicad_tools.mcp.tools.routing``."""\nPATH = "kicad_tools.mcp"\n',
        ),
        ("cli/x.py", "import importlib\nimportlib.import_module(name)\n"),
        ("cli/commands/__init__.py", "from .mcp import run_mcp_command"),
        ("cli/commands/x.py", "from .mcp_clients import list_clients"),
        ("cli/x.py", "from kicad_tools.router import route_auto"),
        ("x.py", "from .cli import mcp"),
    ],
)
def test_scan_ignores_text_and_unrelated_modules(rel, source):
    assert _mcp_imports(rel, source) == [], (rel, source)


# ---------------------------------------------------------------------------
# Runtime: the entry points run with kicad_tools.mcp unimportable
# ---------------------------------------------------------------------------


def _run_without_mcp(body: str, *argv: str) -> dict:
    import json

    code = _MCP_BLOCKER_PRELUDE + textwrap.dedent(body)
    proc = subprocess.run(
        [sys.executable, "-c", code, *argv],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, (
        f"entry point failed with kicad_tools.mcp unimportable (exit {proc.returncode}):\n"
        f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_route_auto_runs_without_kicad_tools_mcp(tmp_path):
    board = tmp_path / "board.kicad_pcb"
    board.write_text(ROUTE_AUTO_BOARD.read_text())
    output = tmp_path / "routed.kicad_pcb"

    report = _run_without_mcp(
        """
        import io
        import json
        import sys

        real_stdout = sys.stdout
        sys.stdout = io.StringIO()
        try:
            from kicad_tools.cli import main as kct_main

            rc = kct_main([
                "route-auto", sys.argv[1], "--net", sys.argv[2],
                "--format", "json", "-o", sys.argv[3],
            ])
            document = json.loads(sys.stdout.getvalue())
        finally:
            sys.stdout = real_stdout

        assert "kicad_tools.router.route_auto" in sys.modules, "route-auto never reached its engine"
        print(json.dumps({
            "rc": rc,
            "command": document["command"],
            "net": document["nets"][0]["net"],
            "mcp": loaded_mcp_modules(),
        }))
        """,
        str(board),
        ROUTE_AUTO_NET,
        str(output),
    )

    assert report["mcp"] == []
    assert (report["command"], report["net"]) == ("route-auto", ROUTE_AUTO_NET)
    assert isinstance(report["rc"], int)


def test_screenshot_runs_without_kicad_tools_mcp(tmp_path):
    """The command reaches its pipeline; kicad-cli is hidden so no render is attempted."""
    board = tmp_path / "board.kicad_pcb"
    board.write_text(ROUTE_AUTO_BOARD.read_text())

    report = _run_without_mcp(
        """
        import io
        import json
        import sys

        import kicad_tools.cli.runner as runner

        runner.find_kicad_cli = lambda: None

        real_stdout = sys.stdout
        sys.stdout = io.StringIO()
        try:
            from kicad_tools.cli import main as kct_main

            rc = kct_main(["screenshot", sys.argv[1], "--format", "json"])
            document = json.loads(sys.stdout.getvalue())
        finally:
            sys.stdout = real_stdout

        assert "kicad_tools.screenshot" in sys.modules, "screenshot never reached its pipeline"
        print(json.dumps({"rc": rc, "document": document, "mcp": loaded_mcp_modules()}))
        """,
        str(board),
    )

    assert report["mcp"] == []
    assert report["rc"] == 1
    assert report["document"]["command"] == "screenshot"
    assert report["document"]["success"] is False
    assert "kicad-cli not found" in report["document"]["error"]


def test_report_figures_import_without_kicad_tools_mcp():
    report = _run_without_mcp(
        """
        import json

        import kicad_tools.report.figures

        assert kicad_tools.report.figures.screenshot_board.__module__ == "kicad_tools.screenshot"
        print(json.dumps({"mcp": loaded_mcp_modules()}))
        """
    )

    assert report["mcp"] == []
