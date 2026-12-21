"""``create_parser()`` must not load the check, creepage or repair engines (Issue #11823).

Every ``kct`` invocation -- ``--version`` included -- builds the full argument
parser before dispatching, so anything ``create_parser()`` imports is paid on
every call.  Three argument-registration sites used to import whole engines
for a handful of literals: ``check_cmd`` (the validate/router stack, numpy,
shapely), ``kicad_tools.creepage.transient_stress`` (numpy, shapely through
the creepage package) and ``repair_plane_split_cmd`` (numpy, shapely through
``drc.repair_plane_split``).  Those literals now live in import-light
``kicad_tools.cli.*_options`` modules; this module pins both halves of that
move: the parser stays light, and the historical import paths still resolve
to the very same objects.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

#: Modules ``create_parser()`` must leave unloaded.
ENGINE_MODULES = (
    "numpy",
    "shapely",
    "kicad_tools.cli.check_cmd",
    "kicad_tools.creepage.transient_stress",
    "kicad_tools.cli.repair_plane_split_cmd",
)


def _fresh(code: str) -> None:
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def _subparser(name: str) -> argparse.ArgumentParser:
    from kicad_tools.cli.parser import create_parser

    parser = create_parser()
    subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return subparsers.choices[name]


def test_create_parser_does_not_load_engines():
    _fresh(
        "import sys\n"
        "from kicad_tools.cli.parser import create_parser\n"
        "create_parser()\n"
        f"loaded = [name for name in {ENGINE_MODULES!r} if name in sys.modules]\n"
        "assert not loaded, f'create_parser() loaded {loaded}'\n"
    )


def test_moved_names_stay_importable_from_their_original_modules():
    from kicad_tools.cli import (
        check_cmd,
        check_options,
        repair_plane_split_cmd,
        repair_plane_split_options,
        transient_pair_stress_options,
    )
    from kicad_tools.creepage import transient_stress
    from kicad_tools.drc import repair_plane_split

    for name in ("add_check_layers_argument", "add_check_scope_arguments"):
        assert getattr(check_cmd, name) is getattr(check_options, name)
    assert (
        repair_plane_split_cmd.add_repair_plane_split_args
        is repair_plane_split_options.add_repair_plane_split_args
    )
    for name in ("CAPTURE_CLASSES", "DEFAULT_CASE_COLUMNS", "DEFAULT_TIME_COLUMN"):
        assert getattr(transient_stress, name) is getattr(transient_pair_stress_options, name)
    for name in ("DEFAULT_MAX_SPAN_MM", "DEFAULT_MAX_TRANSFERS"):
        assert getattr(repair_plane_split, name) is getattr(repair_plane_split_options, name)
        assert getattr(repair_plane_split_cmd, name) is getattr(repair_plane_split_options, name)


def test_parser_choices_and_defaults_are_the_engine_constants():
    from kicad_tools.creepage import transient_stress
    from kicad_tools.drc import repair_plane_split

    pair = {a.dest: a for a in _subparser("transient-pair-stress")._actions}
    assert tuple(pair["capture_class"].choices) == transient_stress.CAPTURE_CLASSES
    assert pair["time_column"].default == transient_stress.DEFAULT_TIME_COLUMN
    assert " / ".join(transient_stress.DEFAULT_CASE_COLUMNS) in pair["case_column"].help

    split = {a.dest: a for a in _subparser("repair-plane-split")._actions}
    assert split["max_transfers"].default == repair_plane_split.DEFAULT_MAX_TRANSFERS
    assert split["max_span_mm"].default == repair_plane_split.DEFAULT_MAX_SPAN_MM
