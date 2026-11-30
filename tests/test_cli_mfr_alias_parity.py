"""Issue #6946: standalone ``--mfr`` parsers must accept every alias ``kct`` advertises.

``kct drc/check/audit/reason/repair-clearance --mfr`` offer
``get_all_manufacturer_names()`` (canonical IDs + aliases such as ``jlc``,
``osh``) but the standalone parsers they forward to only accepted canonical IDs,
so ``kct drc board.kicad_pcb -m jlc`` died with ``invalid choice``.
"""

import argparse
import ast
import contextlib
import importlib
from pathlib import Path

import pytest

from kicad_tools.cli.drc_cmd import build_parser
from kicad_tools.cli.parser import create_parser
from kicad_tools.manufacturers import get_all_manufacturer_names

# (unified subcommand, standalone module)
FORWARDED = [
    ("drc", "kicad_tools.cli.drc_cmd"),
    ("check", "kicad_tools.cli.check_cmd"),
    ("audit", "kicad_tools.cli.audit_cmd"),
    ("reason", "kicad_tools.cli.reason_cmd"),
    ("repair-clearance", "kicad_tools.cli.repair_clearance_cmd"),
]
ALIASES = ["jlc", "osh", " JLC ", " OsH "]


def _mfr_action(parser):
    for action in parser._actions:
        if {"--mfr", "-m"} & set(action.option_strings):
            return action
    return None


def _unified_subparser(name):
    for action in create_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices[name]
    raise AssertionError("no subparsers on unified kct parser")


def test_drc_standalone_choices_cover_unified_choices():
    standalone = _mfr_action(build_parser())
    unified = _mfr_action(_unified_subparser("drc"))
    assert set(unified.choices) <= set(standalone.choices)


@pytest.mark.parametrize("alias", ALIASES)
@pytest.mark.parametrize(("subcommand", "module"), FORWARDED)
def test_standalone_main_does_not_reject_alias(subcommand, module, alias, tmp_path, capsys):
    main = importlib.import_module(module).main
    missing = str(tmp_path / "missing.kicad_pcb")
    with contextlib.suppress(SystemExit):
        main([missing, "-m", alias])
    err = capsys.readouterr().err
    assert "invalid choice" not in err, f"{subcommand} rejected --mfr {alias}: {err}"


def _registry_actions(parser, names):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _registry_actions(child, names)
        elif {"--mfr", "--manufacturer"}.intersection(action.option_strings):
            if action.choices and names.issubset(action.choices):
                yield pytest.param(parser, action, id=parser.prog)


@pytest.mark.parametrize(
    ("parser", "action"),
    list(_registry_actions(create_parser(), set(get_all_manufacturer_names()))),
)
def test_registered_manufacturer_choices_normalize_before_validation(parser, action):
    # Exercise argparse's conversion and choice check for the actual option.
    for spelling in (" JLC ", " OsH ", "JLCPCB"):
        assert parser._get_values(action, [spelling]) == spelling.strip().lower()
    for invalid in ("", "  ", "not-a-known-manufacturer"):
        with pytest.raises(argparse.ArgumentError, match="invalid choice"):
            parser._get_values(action, [invalid])


def test_all_registry_backed_manufacturer_arguments_use_the_shared_converter():
    # Some standalone entry points build their parser inside main().
    cli = Path(__file__).resolve().parents[1] / "src" / "kicad_tools" / "cli"
    missing = []
    for path in cli.rglob("*.py"):
        source = path.read_text()
        if "get_all_manufacturer_names" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or getattr(node.func, "attr", None) != "add_argument":
                continue
            flags = {arg.value for arg in node.args if isinstance(arg, ast.Constant)}
            if not {"--mfr", "--manufacturer"}.intersection(flags):
                continue
            options = {kw.arg: kw.value for kw in node.keywords}
            choices = options.get("choices")
            if choices is not None and "get_all_manufacturer_names" in ast.unparse(choices):
                if getattr(options.get("type"), "id", None) != "normalize_manufacturer_name":
                    missing.append(f"{path.relative_to(cli)}:{node.lineno}")
    assert not missing, f"manufacturer arguments missing the shared converter: {missing}"
