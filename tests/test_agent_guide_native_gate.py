"""The agent primer's native DRC step is a gate that fails on board errors (issue #11804).

``kct agent-guide`` used to give the second DRC engine as a bare
``kicad-cli pcb drc --refill-zones <pcb>``.  That command exits 0 whenever it
writes a report, so an agent that followed only the primer could sign off a
board with errors.  The primer now carries one runnable block with the
acceptance condition of the ``manufacturing-readiness`` skill's Gate 2.

This test does not copy that block -- it **extracts** it from the rendered
guide and checks it three ways, from cheapest to most real:

* **static** -- in every rendered harness the block's flags and ``jq`` rule are
  Gate 2's, read from the skill itself, and no ungated invocation is left;
* **stubbed** -- the block runs under ``bash`` with a fake ``kicad-cli``, so its
  own logic (fresh report, exit status, report check) is tested without KiCad;
* **live** -- the block runs with the real ``kicad-cli`` on the two controls
  from the issue: a warning-only board passes, a board with an error is refused.

The static tests never skip.  The stubbed and live tests skip locally when
``bash``, ``jq`` or ``kicad-cli`` is missing, but FAIL when ``CI`` is set so the
coverage cannot silently vanish.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from kicad_tools.agent_skills.guide import guide_sections, render_guide
from kicad_tools.agent_surfaces import HARNESSES
from kicad_tools.native_concurrency import ENV_HELD, native_slot
from tests.test_signoff_skill_e2e import SKILL, extract_gate_blocks

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE_RENDERS = [None, *HARNESSES]
REPORT = "drc_report.json"
PCB = "board.kicad_pcb"


# ---------------------------------------------------------------------------
# Reading the gate out of the guide, and Gate 2 out of the skill
# ---------------------------------------------------------------------------


def native_gate_blocks(markdown: str) -> list[str]:
    """Return every indented code block of *markdown* that runs ``kicad-cli``, dedented."""
    blocks: list[str] = []
    current: list[str] = []
    previous_blank = True
    for line in [*markdown.splitlines(), ""]:
        if line.startswith("    ") and (current or previous_blank):
            current.append(line)
        else:
            if current:
                blocks.append(textwrap.dedent("\n".join(current)))
            current = []
        previous_blank = not line.strip()
    return [block for block in blocks if "kicad-cli" in block]


def native_gate(harness: str | None = None) -> str:
    """Return the guide's one native DRC gate block, as rendered for *harness*."""
    blocks = native_gate_blocks(render_guide(harness))
    assert len(blocks) == 1, f"expected one native DRC gate block in the guide, found {blocks}"
    return blocks[0]


def _one_line(text: str) -> str:
    """Join backslash continuations and collapse all whitespace."""
    return " ".join(re.sub(r"\\\n", " ", text).split())


def split_gate(block: str) -> tuple[str, list[str], list[str]]:
    """Split the gate into its cleanup line, the DRC argv and the report-check argv."""
    cleanup, _, rest = block.partition("\n")
    drc, chained, check = _one_line(rest).partition(" && ")
    assert chained, f"the DRC and the report check must be one `&&` chain:\n{block}"
    return cleanup, shlex.split(drc), shlex.split(check)


def gate_2_reference() -> tuple[list[str], str]:
    """Return Gate 2's ``kicad-cli`` arguments and its ``jq`` pass rule, from the skill."""
    flat = _one_line(extract_gate_blocks(SKILL.read_text(encoding="utf-8"))[2])
    drc = re.search(r'"\$KICAD_CLI" (pcb drc .*?) <board\.kicad_pcb>', flat)
    rule = re.search(r"jq -e '([^']*)'", flat)
    assert drc and rule, f"could not read Gate 2 out of {SKILL}"
    return shlex.split(drc.group(1)), rule.group(1)


# ---------------------------------------------------------------------------
# Static: the rendered invocation and its acceptance condition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("harness", GUIDE_RENDERS)
def test_native_gate_is_gate_2(harness: str | None) -> None:
    """Same flags, same report, same pass rule as the sign-off skill's Gate 2."""
    cleanup, drc, check = split_gate(native_gate(harness))
    gate_2_args, gate_2_rule = gate_2_reference()

    # Gate 2 writes ``<pcb-dir>/drc_report.json``; the primer runs in that directory.
    expected_args = [arg.replace("<pcb-dir>/", "") for arg in gate_2_args]
    assert drc == ["kicad-cli", *expected_args, "<pcb>"]
    for flag in ("--refill-zones", "--severity-error", "--exit-code-violations"):
        assert flag in drc
    assert drc[drc.index("--format") + 1] == "json"
    assert drc[drc.index("--output") + 1] == REPORT

    # A report left by an earlier run must not be the one that is read.
    assert cleanup == f"rm -f {REPORT}"
    # Zero error-severity violations and zero unconnected items, on that report.
    assert check == ["jq", "-e", gate_2_rule, REPORT]
    assert '.severity == "error"' in gate_2_rule and ".unconnected_items" in gate_2_rule


@pytest.mark.parametrize("harness", GUIDE_RENDERS)
def test_workflow_and_checklist_share_the_one_gate(harness: str | None) -> None:
    """Workflow step 7 and the sign-off checklist name the same gate; no bare command is left."""
    guide = render_guide(harness)
    # The only native DRC invocation in the whole guide is the gate block.
    assert guide.count("kicad-cli pcb drc") == 1

    sections = {s["title"]: s["body"] for s in guide_sections(guide)}
    step_7 = sections["1. Core workflow"].split("7. **Check, engine 2**")[1].split("8. **")[0]
    assert "native DRC gate" in step_7 and "section 3" in step_7

    signoff = sections["3. Sign-off: two engines, no partial credit"]
    assert "the native DRC gate exits **0**" in signoff
    assert native_gate_blocks(signoff) == [native_gate(harness)]


# ---------------------------------------------------------------------------
# Running the block
# ---------------------------------------------------------------------------


def _require(*tools: str) -> None:
    """Skip when a tool is missing -- but fail in CI, where the coverage must not vanish."""
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        reason = f"{', '.join(missing)} not installed"
        if os.environ.get("CI"):
            pytest.fail(f"native DRC gate prerequisite missing in CI: {reason}")
        pytest.skip(reason)


def _run_gate(cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the guide's gate block, as written, on ``board.kicad_pcb`` in *cwd*."""
    return subprocess.run(
        ["bash", "-c", native_gate().replace("<pcb>", PCB)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )


def _diag(proc: subprocess.CompletedProcess[str]) -> str:
    return f"rc={proc.returncode}\nSTDOUT:\n{proc.stdout[-3000:]}\nSTDERR:\n{proc.stderr[-3000:]}"


# --- stubbed: the block's own logic, without KiCad -----------------------------

# A fake ``kicad-cli``: record argv, write the report it is told to (or none),
# and exit with the status it is told to.
_STUB_KICAD_CLI = """\
#!/usr/bin/env bash
printf '%s\\n' "$@" > "$STUB_ARGV"
out=
while [ $# -gt 0 ]; do
  if [ "$1" = "--output" ]; then out=$2; fi
  shift
done
if [ -n "${STUB_REPORT:-}" ] && [ -n "$out" ]; then
  printf '%s' "$STUB_REPORT" > "$out"
fi
exit "${STUB_RC:-0}"
"""

_CLEAN = {"violations": [], "unconnected_items": []}
_WARNING = {
    "violations": [{"type": "track_dangling", "severity": "warning"}],
    "unconnected_items": [],
}
_ERROR = {
    "violations": [{"type": "copper_edge_clearance", "severity": "error"}],
    "unconnected_items": [],
}
_OPEN = {
    "violations": [],
    "unconnected_items": [{"type": "unconnected_items", "severity": "error"}],
}

# (kicad-cli exit status, report it writes or None, does the gate pass?)
_STUB_CASES = {
    "clean": (0, _CLEAN, True),
    "warning-only": (0, _WARNING, True),
    "kicad-cli-exits-5": (5, _ERROR, False),
    "error-in-report-despite-exit-0": (0, _ERROR, False),
    "unconnected-in-report-despite-exit-0": (0, _OPEN, False),
    "no-report-written": (0, None, False),
    "drc-did-not-run": (3, None, False),
}


@pytest.mark.parametrize("case", sorted(_STUB_CASES))
def test_gate_verdict_with_stubbed_kicad_cli(case: str, tmp_path: Path) -> None:
    """The block's exit code is the verdict: 0 only for a fresh, clean report."""
    _require("bash", "jq")
    stub_rc, stub_report, passes = _STUB_CASES[case]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "kicad-cli"
    stub.write_text(_STUB_KICAD_CLI, encoding="utf-8")
    stub.chmod(0o755)
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    (board_dir / PCB).write_text("(kicad_pcb)\n", encoding="utf-8")
    # Every case starts with a clean report from "an earlier run": reading it
    # instead of this run's report would pass a board that was never checked.
    (board_dir / REPORT).write_text(json.dumps(_CLEAN), encoding="utf-8")

    argv_file = tmp_path / "argv.txt"
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(bin_dir), env.get("PATH", "")])
    env["STUB_ARGV"] = str(argv_file)
    env["STUB_RC"] = str(stub_rc)
    env.pop("STUB_REPORT", None)
    if stub_report is not None:
        env["STUB_REPORT"] = json.dumps(stub_report)

    proc = _run_gate(board_dir, env)

    assert (proc.returncode == 0) is passes, _diag(proc)
    if stub_rc != 0:
        # kicad-cli's own status survives: 5 = board errors, anything else = did not run.
        assert proc.returncode == stub_rc, _diag(proc)
    # The flags that make kicad-cli fail on errors reached it, with the JSON report path.
    argv = argv_file.read_text(encoding="utf-8").split("\n")[:-1]
    assert argv[:2] == ["pcb", "drc"] and argv[-1] == PCB, argv
    for flag in ("--refill-zones", "--severity-error", "--exit-code-violations"):
        assert flag in argv, argv
    assert argv[argv.index("--format") + 1] == "json"
    assert argv[argv.index("--output") + 1] == REPORT
    if stub_report is None:
        assert not (board_dir / REPORT).exists(), "the stale report must be deleted first"


# --- live: the issue's two controls on the real kicad-cli ----------------------

_FIXTURE = (
    REPO_ROOT
    / "tests"
    / "fixtures"
    / "fab_dfm_parity"
    / "solder_mask_opening_exposing_trace.kicad_pcb"
)
# The fixture's one track ends in free space inside the 20 x 20 mm outline: a
# dangling-track *warning*.  Ending it at x = 25 instead carries it across the
# outline at x = 20: a copper-to-edge clearance *error*.
_TRACK = "(segment (start 5.55 5) (end 10 5)"
_TRACK_ACROSS_OUTLINE = "(segment (start 5.55 5) (end 25 5)"


@pytest.mark.integration
@pytest.mark.timeout(300)
@pytest.mark.parametrize("case", ["warning-only", "error"])
def test_gate_verdict_on_real_kicad_cli(case: str, tmp_path: Path) -> None:
    """The guide's block passes the warning-only control and refuses the error control."""
    from kicad_tools.cli.runner import find_kicad_cli

    _require("bash", "jq")
    kicad_cli = find_kicad_cli()
    if kicad_cli is None:
        if os.environ.get("CI"):
            pytest.fail("native DRC gate prerequisite missing in CI: kicad-cli not installed")
        pytest.skip("kicad-cli not installed")

    text = _FIXTURE.read_text(encoding="utf-8")
    assert text.count(_TRACK) == 1
    if case == "error":
        text = text.replace(_TRACK, _TRACK_ACROSS_OUTLINE)
    (tmp_path / PCB).write_text(text, encoding="utf-8")

    env = dict(os.environ)
    # The primer says plain ``kicad-cli``; resolve it to the one ``kct`` finds.
    env["PATH"] = os.pathsep.join([str(Path(kicad_cli).parent), env.get("PATH", "")])
    # The block runs kicad-cli straight from bash, which the in-process gate
    # never sees (#9128): charge it against KCT_NATIVE_MAX_CONCURRENCY here.
    with native_slot() as permit:
        proc = _run_gate(tmp_path, {**env, ENV_HELD: "1"} if permit.bounded else env)

    report = json.loads((tmp_path / REPORT).read_text(encoding="utf-8"))
    errors = [v["type"] for v in report["violations"] if v["severity"] == "error"]
    if case == "warning-only":
        assert proc.returncode == 0, _diag(proc)
        assert errors == []
        assert report["unconnected_items"] == []
    else:
        assert proc.returncode == 5, _diag(proc)
        assert errors == ["copper_edge_clearance"], report["violations"]
