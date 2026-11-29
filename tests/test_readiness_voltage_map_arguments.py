"""Safety of the single-map HV readiness receipt across both CLI entry points."""

import pytest

from kicad_tools.cli.parser import create_parser
from kicad_tools.cli.readiness_cmd import build_parser


@pytest.mark.parametrize(
    "build, prefix, field",
    [(build_parser, [], "voltage_map"), (create_parser, ["readiness"], "readiness_voltage_map")],
)
def test_readiness_voltage_map_must_be_unambiguous(build, prefix, field, capsys):
    parser = build()
    args = [*prefix, "bank.kicad_pcb", "--verify"]
    assert getattr(parser.parse_args(args), field) is None
    args += ["--voltage-map", "positive.json"]
    assert getattr(parser.parse_args(args), field) == "positive.json"
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([*args, "--voltage-map", "negative.json"])
    assert exc.value.code == 2
    message = capsys.readouterr().err
    assert "one voltage map" in message
    assert "[[readiness.hv_state]]" in message
