"""The HV options parse identically on every parser that accepts them (Issue #12065).

``kct audit`` and ``kct readiness`` each parse their ``--hv-*`` options twice:
the unified ``kct`` subparser accepts them, the command forwards what it
parsed as a fresh argument list, and the standalone ``audit_cmd`` /
``readiness_cmd`` parser validates that list again.  All four parsers now
register the options through :mod:`kicad_tools.cli.hv_options`.

The expectations below are written out rather than read from that module, so a
changed default or choice has to be changed here on purpose: the forwarding
shims compare against these defaults to decide what to forward.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from unittest.mock import patch

import pytest

from kicad_tools.cli import audit_cmd, readiness_cmd

BOARD = "b.kicad_pcb"

#: (flag, type, default, choices), in the order ``--help`` lists them.
COMMON = (
    ("--hv-net-class", None, "HV", None),
    ("--hv-min", float, None, None),
    ("--hv-standard", None, None, ["iec60664", "iec62368"]),
    ("--hv-working-voltage", float, None, None),
    ("--hv-pollution-degree", int, None, [1, 2, 3]),
    ("--hv-material-group", None, "IIIa", ["I", "II", "IIIa", "IIIb"]),
)
AUDIT_ONLY = (
    ("--hv-overvoltage-category", None, "II", ["I", "II", "III", "IV"]),
    ("--hv-insulation", None, "basic", ["basic", "supplementary", "reinforced"]),
)

#: parser id -> (command, prefix the parser puts before ``hv_*`` in the namespace)
PARSERS = {
    "audit-unified": ("audit", "audit_"),
    "audit-standalone": ("audit", ""),
    "readiness-unified": ("readiness", "readiness_"),
    "readiness-standalone": ("readiness", ""),
}
ALL = sorted(PARSERS)
AUDIT = [parser_id for parser_id in ALL if PARSERS[parser_id][0] == "audit"]
READINESS = [parser_id for parser_id in ALL if PARSERS[parser_id][0] == "readiness"]

#: One non-default value per option: (argv, parsed value).
NONDEFAULT = {
    "--hv-net-class": ("MAINS", "MAINS"),
    "--hv-min": ("6.4", 6.4),
    "--hv-standard": ("iec62368", "iec62368"),
    "--hv-working-voltage": ("230", 230.0),
    "--hv-pollution-degree": ("3", 3),
    "--hv-material-group": ("II", "II"),
    "--hv-overvoltage-category": ("III", "III"),
    "--hv-insulation": ("reinforced", "reinforced"),
}


def _name(flag: str) -> str:
    return flag[2:].replace("-", "_")


def _expected(command: str) -> tuple:
    return COMMON + AUDIT_ONLY if command == "audit" else COMMON


def _standalone_audit_parser() -> argparse.ArgumentParser:
    """The parser ``audit_cmd.main`` builds, captured just before it parses."""
    captured: list[argparse.ArgumentParser] = []

    def capture(self, *args, **kwargs):
        captured.append(self)
        raise SystemExit(0)

    with patch.object(argparse.ArgumentParser, "parse_args", capture):
        with pytest.raises(SystemExit):
            audit_cmd.main([BOARD])
    (parser,) = captured
    return parser


@pytest.fixture(scope="module")
def parsers() -> dict[str, argparse.ArgumentParser]:
    from kicad_tools.cli.parser import create_parser

    top = create_parser()
    unified = next(a for a in top._actions if isinstance(a, argparse._SubParsersAction)).choices
    return {
        "audit-unified": unified["audit"],
        "audit-standalone": _standalone_audit_parser(),
        "readiness-unified": unified["readiness"],
        "readiness-standalone": readiness_cmd.build_parser(),
    }


def _hv_values(parsers, parser_id: str, argv: list[str]) -> dict[str, object]:
    """Parse *argv* and return the HV values keyed by their unprefixed name."""
    command, prefix = PARSERS[parser_id]
    args = parsers[parser_id].parse_args(argv)
    return {_name(flag): getattr(args, prefix + _name(flag)) for flag, *_ in _expected(command)}


def _defaults(command: str) -> dict[str, object]:
    return {_name(flag): default for flag, _type, default, _choices in _expected(command)}


@pytest.mark.parametrize("parser_id", ALL)
def test_parser_declares_its_hv_options(parsers, parser_id):
    """Same flags, order, types, defaults and choices; audit alone has the last two."""
    command, prefix = PARSERS[parser_id]
    declared = [
        (a.option_strings, a.dest, a.type, a.default, a.choices, a.nargs, a.required)
        for a in parsers[parser_id]._actions
        if any(option.startswith("--hv-") for option in a.option_strings)
    ]
    assert declared == [
        ([flag], prefix + _name(flag), type_, default, choices, None, False)
        for flag, type_, default, choices in _expected(command)
    ]


@pytest.mark.parametrize("parser_id", ALL)
def test_only_the_unified_readiness_parser_names_its_values(parsers, parser_id):
    placeholders = {"--hv-net-class": "NAME", "--hv-min": "MM", "--hv-working-voltage": "V"}
    metavars = {
        a.option_strings[0]: a.metavar
        for a in parsers[parser_id]._actions
        if a.option_strings and a.option_strings[0] in placeholders
    }
    expected = placeholders if parser_id == "readiness-unified" else dict.fromkeys(placeholders)
    assert metavars == expected


@pytest.mark.parametrize("parser_id", ALL)
def test_omitted_options_take_the_defaults(parsers, parser_id):
    assert _hv_values(parsers, parser_id, [BOARD]) == _defaults(PARSERS[parser_id][0])


@pytest.mark.parametrize("parser_id", ALL)
def test_explicit_zero_is_a_value_not_an_omission(parsers, parser_id):
    values = _hv_values(parsers, parser_id, [BOARD, "--hv-min", "0", "--hv-working-voltage", "0"])
    for name in ("hv_min", "hv_working_voltage"):
        assert values[name] == 0.0
        assert isinstance(values[name], float)


@pytest.mark.parametrize("parser_id", ALL)
def test_nondefault_values_are_parsed_and_typed(parsers, parser_id):
    command = PARSERS[parser_id][0]
    argv = [BOARD]
    expected: dict[str, object] = {}
    for flag, *_ in _expected(command):
        text, value = NONDEFAULT[flag]
        argv += [flag, text]
        expected[_name(flag)] = value
    values = _hv_values(parsers, parser_id, argv)
    assert values == expected
    assert {name: type(value) for name, value in values.items()} == {
        name: type(value) for name, value in expected.items()
    }
    assert values != _defaults(command)


@pytest.mark.parametrize("parser_id", ALL)
def test_every_declared_choice_is_accepted(parsers, parser_id):
    command = PARSERS[parser_id][0]
    for flag, _type, _default, choices in _expected(command):
        for choice in choices or ():
            values = _hv_values(parsers, parser_id, [BOARD, flag, str(choice)])
            assert values[_name(flag)] == choice, (flag, choice)


INVALID = [
    ("--hv-standard", "ul60950"),
    ("--hv-standard", "IEC60664"),
    ("--hv-pollution-degree", "0"),
    ("--hv-pollution-degree", "4"),
    ("--hv-pollution-degree", "2.0"),
    ("--hv-material-group", "III"),
    ("--hv-material-group", "iiia"),
    ("--hv-min", "wide"),
    ("--hv-working-voltage", "230V"),
]
AUDIT_INVALID = [
    ("--hv-overvoltage-category", "V"),
    ("--hv-overvoltage-category", "2"),
    ("--hv-insulation", "double"),
    ("--hv-insulation", "Basic"),
]


@pytest.mark.parametrize(
    ("parser_id", "flag", "value"),
    [(parser_id, *case) for parser_id in ALL for case in INVALID]
    + [(parser_id, *case) for parser_id in AUDIT for case in AUDIT_INVALID],
)
def test_invalid_values_are_rejected(parsers, capsys, parser_id, flag, value):
    with pytest.raises(SystemExit) as exit_info:
        parsers[parser_id].parse_args([BOARD, flag, value])
    assert exit_info.value.code == 2
    assert f"argument {flag}: invalid" in capsys.readouterr().err


@pytest.mark.parametrize("parser_id", READINESS)
@pytest.mark.parametrize("flag", [flag for flag, *_ in AUDIT_ONLY])
def test_readiness_rejects_the_audit_only_options(parsers, capsys, parser_id, flag):
    """Even at the value ``kct audit`` defaults to."""
    default = next(default for name, _type, default, _choices in AUDIT_ONLY if name == flag)
    with pytest.raises(SystemExit) as exit_info:
        parsers[parser_id].parse_args([BOARD, flag, default])
    assert exit_info.value.code == 2
    assert f"unrecognized arguments: {flag} {default}" in capsys.readouterr().err


def _explicit(command: str, values: dict[str, tuple[str, object]] | None) -> list[str]:
    """Every HV option of *command*, at its default or at the *values* given."""
    argv: list[str] = []
    for flag, _type, default, _choices in _expected(command):
        if values is not None:
            argv += [flag, values[flag][0]]
        elif default is not None:
            argv += [flag, default]
    return argv


@pytest.mark.parametrize("command", ["audit", "readiness"])
@pytest.mark.parametrize("case", ["omitted", "zero", "explicit-defaults", "nondefault"])
def test_forwarded_arguments_parse_to_what_the_user_typed(
    parsers, monkeypatch, tmp_path, command, case
):
    """``kct <command>`` forwards an argument list the standalone parser reads the same way.

    The shims drop a value that equals the default they expect, so a default
    changed in ``hv_options`` alone would lose an explicitly typed value here.
    """
    from kicad_tools.cli import main

    argv = {
        "omitted": [],
        "zero": ["--hv-min", "0", "--hv-working-voltage", "0"],
        "explicit-defaults": _explicit(command, None),
        "nondefault": _explicit(command, NONDEFAULT),
    }[case]
    module = audit_cmd if command == "audit" else readiness_cmd
    forwarded: list[list[str]] = []
    monkeypatch.setattr(module, "main", lambda sub_argv, *a, **k: forwarded.append(sub_argv) or 0)
    monkeypatch.chdir(tmp_path)

    assert main([command, BOARD, *argv]) == 0
    (sub_argv,) = forwarded
    standalone = f"{command}-standalone"
    assert _hv_values(parsers, standalone, sub_argv) == _hv_values(
        parsers, standalone, [BOARD, *argv]
    )


def test_parser_construction_leaves_the_audit_and_readiness_engines_unloaded():
    """``create_parser()`` runs on every ``kct`` call; the shared options stay import-light."""
    engines = ("kicad_tools.audit", "kicad_tools.cli.audit_cmd", "kicad_tools.cli.readiness_cmd")
    code = (
        "import sys\n"
        "from kicad_tools.cli.parser import create_parser\n"
        "create_parser()\n"
        "assert 'kicad_tools.cli.hv_options' in sys.modules\n"
        f"loaded = [name for name in {engines!r} if name in sys.modules]\n"
        "assert not loaded, f'create_parser() loaded {loaded}'\n"
    )
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
