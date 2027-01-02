"""One net key for the creepage census, rule export and the router (#12419)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from kicad_tools.core import _net_key
from kicad_tools.creepage import engine, export_rules
from kicad_tools.router import pairwise_clearance


@pytest.mark.parametrize("module", [engine, export_rules, pairwise_clearance])
def test_consumers_share_one_implementation(module):
    assert module._norm_net_key is _net_key._norm_net_key


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("", ""),
        ("/", ""),
        ("AC_LINE", "AC_LINE"),
        ("/AC_LINE", "AC_LINE"),
        ("//AC_LINE", "/AC_LINE"),  # only one slash is stripped
        ("/PWR/LINE", "PWR/LINE"),  # the sheet path is not collapsed
        ("PWR/LINE", "PWR/LINE"),
        ("/Ω_SENSE", "Ω_SENSE"),
    ],
)
def test_strips_exactly_one_leading_slash(name, key):
    assert _net_key._norm_net_key(name) == key
    assert pairwise_clearance.normalize_net_key(name) == key


def test_router_import_does_not_load_creepage_engine():
    code = (
        "import sys, kicad_tools.router.pairwise_clearance; "
        "sys.exit('kicad_tools.creepage.engine' in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
