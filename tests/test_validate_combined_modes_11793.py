"""``kct validate`` runs every check it is asked for (issue #11793).

``kct validate --sync --lvs`` is the command the agent guide gives for its
"0 sync drift" sign-off condition.  The dispatcher used to return from the
first mode flag it found, so that command ran the LVS component match alone:
on a board whose input header had its two pad nets swapped it printed
``LVS: CLEAN`` and exited 0, and nothing said the netlist sync had not run.

The fixture is board 01 (``boards/01-voltage-divider``): J1.1 on ``VIN`` and
J1.2 on ``GND``.  Swapping those two pad nets leaves every component matched
by reference, value and footprint, so only the netlist sync can see it.

The first group executes the guide's own command, exactly as rendered, with
its ``<sch>`` and ``<pcb>`` placeholders filled in.  ``test_agent_guide_commands``
only parses the guide's commands, which cannot see a check that never ran.
"""

from __future__ import annotations

import json
import shlex
import shutil
from pathlib import Path

import pytest

from kicad_tools.agent_skills.guide import guide_sections, render_guide
from kicad_tools.agent_surfaces import HARNESSES
from kicad_tools.cli import main, validate_lvs_cmd, validate_sync_cmd
from kicad_tools.cli.commands import validation
from tests.test_agent_guide_commands import extract_invocations
from tests.test_validate_sync_pad_nets import _set_pad_net

BOARD01 = Path(__file__).resolve().parents[1] / "boards" / "01-voltage-divider" / "output"
SCH = BOARD01 / "voltage_divider.kicad_sch"
PCB = BOARD01 / "voltage_divider.kicad_pcb"

MODES = ("sync", "connectivity", "consistency", "lvs", "placement")


def _sync_commands(markdown: str) -> list[str]:
    """The ``kct validate`` lines in *markdown* that ask for the netlist sync."""
    return [
        cmd
        for cmd in extract_invocations(markdown)
        if cmd.startswith("kct validate ") and "--sync" in shlex.split(cmd)
    ]


def _guide_sync_commands() -> list[str]:
    """Every distinct sync command in the guide, rendered for each harness."""
    commands: list[str] = []
    for harness in (None, *HARNESSES):
        for cmd in _sync_commands(render_guide(harness)):
            if cmd not in commands:
                commands.append(cmd)
    return commands


GUIDE_SYNC_COMMANDS = _guide_sync_commands()


@pytest.fixture
def clean_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Board 01's committed schematic and PCB, copied unmodified."""
    assert SCH.exists() and PCB.exists(), "board 01 artifacts are committed with the repo"
    sch = tmp_path / SCH.name
    pcb = tmp_path / PCB.name
    shutil.copy(SCH, sch)
    shutil.copy(PCB, pcb)
    return sch, pcb


@pytest.fixture
def swapped_pair(clean_pair: tuple[Path, Path]) -> tuple[Path, Path]:
    """The same pair with J1's two pad nets exchanged on the PCB only."""
    sch, pcb = clean_pair
    text = pcb.read_text()
    text = _set_pad_net(text, "J1", "1", "GND")
    text = _set_pad_net(text, "J1", "2", "VIN")
    pcb.write_text(text)
    return sch, pcb


def _guide_argv(cmd: str, sch: Path, pcb: Path) -> list[str]:
    """*cmd* as the argv an agent runs, with the guide's placeholders filled in."""
    values = {"<sch>": str(sch), "<pcb>": str(pcb)}
    argv = [values.get(token, token) for token in shlex.split(cmd)[1:]]
    leftover = [token for token in argv if token.startswith("<")]
    assert not leftover, (
        f"`{cmd}` has placeholder(s) {leftover} this test cannot fill: the sign-off "
        "command must name the schematic and the board explicitly (issue #11793)"
    )
    return argv


def _validate(*argv: str, sch: Path, pcb: Path) -> list[str]:
    return ["validate", *argv, "--schematic", str(sch), "--pcb", str(pcb)]


# --- the guide's sign-off command, executed as rendered -------------------------


def test_guide_sign_off_names_a_sync_command() -> None:
    # Guard the extraction: the sign-off section's "0 sync drift" condition
    # names a command, and it is one of those executed below.
    sign_off = [s["body"] for s in guide_sections(render_guide()) if "sync drift" in s["body"]]
    assert len(sign_off) == 1
    assert _sync_commands(sign_off[0])


@pytest.mark.parametrize("cmd", GUIDE_SYNC_COMMANDS)
def test_guide_sign_off_command_fails_on_swapped_header(
    cmd: str, swapped_pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(_guide_argv(cmd, *swapped_pair))
    out = capsys.readouterr().out
    assert exit_code != 0, f"`{cmd}` passed a board whose J1 pad nets are swapped:\n{out}"
    assert "J1.1" in out and "J1.2" in out


@pytest.mark.parametrize("cmd", GUIDE_SYNC_COMMANDS)
def test_guide_sign_off_command_passes_on_unmodified_pair(
    cmd: str, clean_pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(_guide_argv(cmd, *clean_pair))
    captured = capsys.readouterr()
    assert exit_code == 0, captured.out + captured.err


@pytest.mark.parametrize("cmd", GUIDE_SYNC_COMMANDS)
def test_guide_sign_off_command_writes_one_json_document(
    cmd: str, swapped_pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main([*_guide_argv(cmd, *swapped_pair), "--format", "json"])
    # json.loads rejects trailing data, so two documents would fail here.
    document = json.loads(capsys.readouterr().out)
    assert exit_code != 0
    assert document["exit_code"] == exit_code
    assert document["verdict"] == "fail"
    named = {f"{i['reference']}.{i['pin']}" for i in document["checks"]["sync"]["issues"]}
    assert named == {"J1.1", "J1.2"}


# --- the dispatcher ---------------------------------------------------------------


@pytest.mark.parametrize("output_format", ["table", "summary", "json"])
def test_flag_order_does_not_change_the_result(
    output_format: str, swapped_pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    sch, pcb = swapped_pair
    runs = []
    for flags in (("--sync", "--lvs"), ("--lvs", "--sync")):
        code = main(_validate(*flags, "--format", output_format, sch=sch, pcb=pcb))
        runs.append((code, capsys.readouterr().out))
    assert runs[0] == runs[1]
    assert runs[0][0] == 1


@pytest.mark.parametrize("pair", ["clean_pair", "swapped_pair"])
def test_json_holds_each_check_under_its_own_name(
    pair: str, request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str]
) -> None:
    """``checks.<name>`` is the document that check writes when run alone."""
    sch, pcb = request.getfixturevalue(pair)
    alone = {}
    for name in ("sync", "lvs"):
        code = main(_validate(f"--{name}", "--format", "json", sch=sch, pcb=pcb))
        alone[name] = (code, json.loads(capsys.readouterr().out))

    code = main(_validate("--sync", "--lvs", "--format", "json", sch=sch, pcb=pcb))
    document = json.loads(capsys.readouterr().out)

    assert list(document) == ["checks", "check_exit_codes", "verdict", "exit_code"]
    assert document["checks"] == {name: doc for name, (_, doc) in alone.items()}
    assert document["check_exit_codes"] == {name: rc for name, (rc, _) in alone.items()}
    expected = 1 if pair == "swapped_pair" else 0
    assert code == document["exit_code"] == expected
    assert document["verdict"] == ("fail" if expected else "pass")


@pytest.mark.parametrize("pair", ["clean_pair", "swapped_pair"])
@pytest.mark.parametrize("output_format", ["table", "summary", "json"])
@pytest.mark.parametrize(
    ("flag", "module"), [("--sync", validate_sync_cmd), ("--lvs", validate_lvs_cmd)]
)
def test_single_mode_output_is_the_check_s_own(
    flag: str,
    module,
    output_format: str,
    pair: str,
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One mode flag still prints exactly what that check prints, nothing added."""
    sch, pcb = request.getfixturevalue(pair)
    direct = ["--schematic", str(sch), "--pcb", str(pcb)]
    if output_format != "table":
        direct += ["--format", output_format]
    expected_code = module.main(direct)
    expected = capsys.readouterr()

    code = main(_validate(flag, "--format", output_format, sch=sch, pcb=pcb))
    actual = capsys.readouterr()

    assert (code, actual.out, actual.err) == (expected_code, expected.out, expected.err)


def test_text_output_ends_with_a_verdict_for_every_check(
    swapped_pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    # The LVS block prints "LVS CLEAN" after the sync block's errors; the last
    # lines must not leave that as the final word.
    sch, pcb = swapped_pair
    assert main(_validate("--sync", "--lvs", sch=sch, pcb=pcb)) == 1
    tail = capsys.readouterr().out.rstrip().splitlines()[-3:]
    assert tail == [
        "VALIDATE: FAILED - 1 of 2 checks failed",
        "  --sync: FAILED (exit 1)",
        "  --lvs: passed",
    ]


@pytest.mark.parametrize("output_format", ["table", "json"])
def test_inputs_that_cannot_serve_every_check_are_an_error(
    output_format: str, clean_pair: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """``--sync`` takes a schematic and a PCB positionally; ``--lvs`` does not.

    The pair is clean, so a run that skipped LVS would exit 0.
    """
    sch, pcb = clean_pair
    argv = ["validate", "--sync", "--lvs", str(sch), str(pcb), "--format", output_format]
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert "kct validate --lvs could not run" in captured.err
    if output_format == "json":
        assert captured.out == ""


def _fake_checks(monkeypatch: pytest.MonkeyPatch, codes: dict[str, int | None]) -> list[str]:
    """Replace each mode's handler; a ``None`` code prints no document and returns 1."""
    ran: list[str] = []

    def fake(name: str):
        def run(args) -> int:
            ran.append(name)
            code = codes[name]
            if code is None:
                return 1
            print(json.dumps({"check": name}) if args.validate_format == "json" else name)
            return code

        return run

    for name in MODES:
        monkeypatch.setattr(validation, f"run_validate_{name}_command", fake(name))
    return ran


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ({"sync": 0, "lvs": 0}, 0),
        ({"sync": 1, "lvs": 0}, 1),
        ({"sync": 0, "lvs": 1}, 1),
        # Warnings under --strict exit 2; errors outrank them in either order.
        ({"sync": 0, "lvs": 2}, 2),
        ({"sync": 2, "lvs": 1}, 1),
        ({"sync": 1, "lvs": 2}, 1),
        ({"sync": 0, "connectivity": 0, "consistency": 0, "lvs": 2, "placement": 0}, 2),
        ({"sync": 0, "connectivity": 0, "consistency": 1, "lvs": 2, "placement": 0}, 1),
    ],
)
@pytest.mark.parametrize("output_format", ["table", "summary", "json"])
def test_combined_exit_code(
    codes: dict[str, int],
    expected: int,
    output_format: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ran = _fake_checks(monkeypatch, dict(codes))
    # Flags given in reverse: every selected check still runs, in one fixed order.
    flags = [f"--{name}" for name in reversed(codes)]
    assert main(["validate", *flags, "--format", output_format]) == expected
    assert ran == [name for name in MODES if name in codes]
    out = capsys.readouterr().out
    if output_format == "json":
        document = json.loads(out)
        assert document["check_exit_codes"] == {name: codes[name] for name in ran}
        assert document["checks"] == {name: {"check": name} for name in ran}
        assert (document["verdict"], document["exit_code"]) == (
            "fail" if expected else "pass",
            expected,
        )


def test_json_check_without_a_document_fails_the_whole_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A document holding only the checks that ran would read as a partial pass.
    ran = _fake_checks(monkeypatch, {"sync": 0, "lvs": None})
    assert main(["validate", "--sync", "--lvs", "--format", "json"]) == 1
    captured = capsys.readouterr()
    assert ran == ["sync", "lvs"]
    assert captured.out == ""
    assert "kct validate --lvs could not run" in captured.err
    assert "no JSON document written" in captured.err


def test_sole_modes_still_refuse_a_combination(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["validate", "--channel-intent", "intent.json", "--sync", "--lvs"]) == 2
    assert "sole validation mode" in capsys.readouterr().err
