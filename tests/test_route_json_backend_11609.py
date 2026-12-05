"""Router backend reporting in ``kct route --format json`` (Issue #11609).

Verifies that ``get_routing_diagnostics_json`` and every ``kct route --format json``
finishing path (direct single-attempt and default layer escalation) emit a top-level
``backend`` object copied from ``router.backend_info`` without re-probing the
extension, covering:

- C++ active (built extension under ``--backend auto`` / default)
- Forced Python (``--backend python``)
- Unavailable C++ fallback (``--backend auto`` when the extension is absent)
- Mock / test-double routers without a dict-valued ``backend_info``
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from kicad_tools.cli import main as kct_main
from kicad_tools.router import cpp_backend
from kicad_tools.router.core import Autorouter
from kicad_tools.router.output import get_routing_diagnostics_json
from kicad_tools.router.rules import DesignRules
from tests.conftest import require_router_cpp

PCB = Path(__file__).resolve().parent / "fixtures" / "projects" / "test_project.kicad_pcb"

BASE_ROUTE_FLAGS = [
    "--format",
    "json",
    "--skip-drc",
    "--no-optimize",
    "--no-sync-check",
    "--no-auto-pour",
    "--no-placement-feedback",
    "--oracle-rounds",
    "0",
    "--no-current-paths",
]

BACKEND_DOC_KEYS = ("active", "available", "version", "unavailable_reason", "forced")


def _rules() -> DesignRules:
    return DesignRules(
        grid_resolution=0.25,
        trace_width=0.2,
        trace_clearance=0.2,
        via_drill=0.3,
        via_diameter=0.6,
    )


def _route_json(tmp_path: Path, capsys, extra: list[str]) -> tuple[int, dict]:
    pcb = tmp_path / PCB.name
    shutil.copy(PCB, pcb)
    rc = kct_main(
        ["route", str(pcb), "-o", str(tmp_path / "out.kicad_pcb"), *BASE_ROUTE_FLAGS, *extra]
    )
    out = capsys.readouterr().out
    return rc, json.loads(out)


# ---------------------------------------------------------------------------
# Unit tests on get_routing_diagnostics_json / _backend_report_block
# ---------------------------------------------------------------------------


def test_diagnostics_json_reports_cpp_backend_when_active():
    require_router_cpp()
    router = Autorouter(30, 20, rules=_rules(), force_python=False, adaptive_grid=False)

    doc = get_routing_diagnostics_json(router, {}, 0)
    json.dumps(doc)

    backend = doc["backend"]
    assert backend["active"] == "cpp"
    assert backend["available"] is True
    assert isinstance(backend["version"], str) and backend["version"]
    assert "forced" not in backend
    assert "unavailable_reason" not in backend
    assert "fallback_stats" not in backend
    assert "platform" not in backend


def test_diagnostics_json_reports_forced_python_backend():
    require_router_cpp()
    router = Autorouter(30, 20, rules=_rules(), force_python=True, adaptive_grid=False)

    doc = get_routing_diagnostics_json(router, {}, 0)
    json.dumps(doc)

    backend = doc["backend"]
    assert backend["active"] == "python"
    assert backend["available"] is True
    assert backend["forced"] is True
    assert "version" in backend
    assert "unavailable_reason" not in backend
    assert "fallback_stats" not in backend
    assert "platform" not in backend


def test_diagnostics_json_reports_unavailable_reason_when_cpp_missing(monkeypatch):
    reason = "stub: C++ router extension not built"
    monkeypatch.setattr(cpp_backend, "_CPP_AVAILABLE", False)
    monkeypatch.setattr(cpp_backend, "_CPP_IMPORT_ERROR", reason)

    router = Autorouter(30, 20, rules=_rules(), force_python=False, adaptive_grid=False)

    doc = get_routing_diagnostics_json(router, {}, 0)
    json.dumps(doc)

    backend = doc["backend"]
    assert backend == {
        "active": "python",
        "available": False,
        "version": "pure-python",
        "unavailable_reason": reason,
    }
    assert "forced" not in backend


def test_diagnostics_json_reports_forced_and_reason_when_python_forced_and_cpp_missing(monkeypatch):
    reason = "stub: C++ router extension not built"
    monkeypatch.setattr(cpp_backend, "_CPP_AVAILABLE", False)
    monkeypatch.setattr(cpp_backend, "_CPP_IMPORT_ERROR", reason)

    router = Autorouter(30, 20, rules=_rules(), force_python=True, adaptive_grid=False)

    doc = get_routing_diagnostics_json(router, {}, 0)
    json.dumps(doc)

    assert doc["backend"] == {
        "active": "python",
        "available": False,
        "version": "pure-python",
        "unavailable_reason": reason,
        "forced": True,
    }


def test_diagnostics_json_does_not_reprobe_extension(monkeypatch):
    def _fail_probe(*args, **kwargs):
        raise AssertionError("probe_backend_info must not be called when formatting JSON")

    monkeypatch.setattr(cpp_backend, "probe_backend_info", _fail_probe)
    router = Autorouter(30, 20, rules=_rules(), force_python=True, adaptive_grid=False)

    doc = get_routing_diagnostics_json(router, {}, 0)
    assert doc["backend"]["active"] == "python"


def test_diagnostics_json_omits_backend_for_mock_router():
    """A MagicMock router must not put a non-serializable ``backend`` value in JSON."""
    from kicad_tools.router.output import _backend_report_block

    assert _backend_report_block(MagicMock()) is None


# ---------------------------------------------------------------------------
# End-to-end CLI tests across direct and escalation JSON finishing paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path_flags",
    [
        pytest.param(["--no-auto-layers"], id="direct"),
        pytest.param([], id="escalation"),
    ],
)
def test_cli_json_reports_cpp_backend(tmp_path, capsys, path_flags):
    require_router_cpp()
    _, doc = _route_json(tmp_path, capsys, path_flags)

    backend = doc["backend"]
    assert backend["active"] == "cpp"
    assert backend["available"] is True
    assert isinstance(backend["version"], str) and backend["version"]
    assert "forced" not in backend
    assert "unavailable_reason" not in backend
    assert "fallback_stats" not in backend
    assert "platform" not in backend


@pytest.mark.parametrize(
    "path_flags",
    [
        pytest.param(["--no-auto-layers"], id="direct"),
        pytest.param([], id="escalation"),
    ],
)
def test_cli_json_reports_forced_python_backend(tmp_path, capsys, path_flags):
    require_router_cpp()
    _, doc = _route_json(tmp_path, capsys, [*path_flags, "--backend", "python"])

    backend = doc["backend"]
    assert backend["active"] == "python"
    assert backend["available"] is True
    assert backend["forced"] is True
    assert "version" in backend
    assert "unavailable_reason" not in backend


@pytest.mark.parametrize(
    "path_flags",
    [
        pytest.param(["--no-auto-layers"], id="direct"),
        pytest.param([], id="escalation"),
    ],
)
def test_cli_json_reports_unavailable_reason_under_auto(tmp_path, capsys, monkeypatch, path_flags):
    reason = "stub: router_cpp missing"
    monkeypatch.setattr(cpp_backend, "_CPP_AVAILABLE", False)
    monkeypatch.setattr(cpp_backend, "_CPP_IMPORT_ERROR", reason)
    monkeypatch.setenv("KICAD_TOOLS_NO_AUTO_BUILD", "1")

    _, doc = _route_json(tmp_path, capsys, [*path_flags, "--backend", "auto"])

    backend = doc["backend"]
    assert backend["active"] == "python"
    assert backend["available"] is False
    assert backend["version"] == "pure-python"
    assert backend["unavailable_reason"] == reason
    assert "forced" not in backend


def test_machine_output_doc_lists_backend_keys():
    doc = (
        Path(__file__).resolve().parents[1] / "docs" / "reference" / "machine-output.md"
    ).read_text()
    for key in BACKEND_DOC_KEYS:
        assert f"`{key}`" in doc, key
