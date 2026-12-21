"""The manual tapeout route delegates every applicable sign-off gate (issue #11789).

``tapeout`` offers two ways to run its manufacturing pre-gates: invoke
``manufacturing-readiness`` and confirm it signs off, or run that skill's
``# sign-off gate N`` blocks by hand.  The by-hand list stopped at gate 3, so
an HV board could reach packaging without the isolation audit that the sibling
skill -- and ``kct readiness`` -- require of it.

These tests read the text the way an operator does: install the skills, open
the installed ``tapeout``, follow the file it names to the sibling skill, and
take the gate list from there.

* The delegation tests never skip.  A gate block the sibling defines and
  ``tapeout`` does not delegate fails CI, as does a gate ``tapeout`` runs
  under a different condition than the sibling states.
* The coupon tests run the delegated isolation block on the synthetic HV
  coupon from ``tests/creepage/fixtures.py``: the below-requirement coupon is
  refused, the compliant one passes.  Board 00 is the low-voltage control --
  it owes exactly the three gates ``tests/test_signoff_skill_e2e.py`` runs on
  it.  They skip locally without ``jq`` but FAIL when ``CI`` is set.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from kicad_tools._shapely import has_shapely
from kicad_tools.agent_skills import DEFAULT_HARNESS, LAYOUTS, install_skills
from kicad_tools.agent_surfaces import render
from kicad_tools.audit import check_isolation
from kicad_tools.schema.pcb import PCB
from tests.creepage.fixtures import board_two_pad_gap_source
from tests.test_signoff_skill_e2e import (
    BOARD_DIR,
    GATES,
    PCB_NAME,
    _render,
    _tool_env,
    extract_gate_blocks,
)

SIBLING = "manufacturing-readiness"
ALWAYS = "always"

# A sibling block the pre-gate route names, anywhere in its text.
_MARKER_RE = re.compile(r"`# sign-off gate (\d+)`")
# ... and the condition its list item states for it:
#   4. **Isolation pre-gate** (`# sign-off gate 4`, HV / mains boards only) -- ...
_CONDITION_RE = re.compile(
    r"^\d+\. \*\*[^*]+\*\* \(`# sign-off gate (\d+)`, ([^)]+)\) — ", re.MULTILINE
)
# The sibling states a gate's condition in its own heading:
#   ### Gate 4 -- HV / isolation creepage gate (conditional: mains/HV boards only)
_SIBLING_GATE_RE = re.compile(r"^### Gate (\d+) — (.*)$", re.MULTILINE)
# An optional input line of a gate block:  [--hv-insulation <basic|...>] \
_OPTIONAL_LINE_RE = re.compile(r"^[ \t]*\[--[\w-]+ <[^>\n]+>\] \\\n", re.MULTILINE)
_FLAG_VALUE_RE = re.compile(r"(--[\w-]+) <[^>\n]+>")
_PLACEHOLDER_RE = re.compile(r"<[^<>\n]+>")

# The requirement the coupon is judged against: 230 V mains, pollution degree 2
# (basic insulation, OVC II by default) needs 1.5 mm of clearance (issue #7057).
HV_INPUTS = {
    "--hv-standard": "iec60664",
    "--hv-working-voltage": "230",
    "--hv-pollution-degree": "2",
}


def _section(text: str, heading: str) -> str:
    """Return the body under the first heading starting with *heading*."""
    level = len(heading) - len(heading.lstrip("#"))
    start = re.search(rf"^{re.escape(heading)}.*$", text, re.MULTILINE)
    assert start, f"heading {heading!r} not found"
    end = re.search(rf"^#{{1,{level}}} ", text[start.end() :], re.MULTILINE)
    return text[start.end() : start.end() + end.start()] if end else text[start.end() :]


@dataclass(frozen=True)
class ManualRoute:
    """What the installed ``tapeout`` tells an operator running pre-gates by hand."""

    tapeout: str
    #: gate number -> the condition tapeout runs it under (``always`` or prose).
    delegated: dict[int, str]
    #: gate number -> the sibling's bash block, from the file tapeout names.
    blocks: dict[int, str]
    #: gates the sibling's own headings mark conditional.
    sibling_conditional: frozenset[int]

    def required(self, *, hv_board: bool) -> list[int]:
        """Gates the route owes a board, in order."""
        return sorted(g for g, when in self.delegated.items() if hv_board or when == ALWAYS)


def install_route(root: Path, harness: str = DEFAULT_HARNESS) -> ManualRoute:
    """Install the skills under *root* and read the manual pre-gate route."""
    layout = LAYOUTS[harness]
    install_skills(root / layout.project_dir, harness)
    tapeout_rel = render("{{skill-file:tapeout}}", harness)
    sibling_rel = render(f"{{{{skill-file:{SIBLING}}}}}", harness)
    tapeout = (root / tapeout_rel).read_text(encoding="utf-8")

    pregates = _section(tapeout, "### Pre-gates")
    # Follow the path the route itself gives, not one the test assumes.
    assert f"`{sibling_rel}`" in pregates, (
        f"the installed pre-gate route no longer names {sibling_rel} as the source of its blocks"
    )
    sibling = (root / sibling_rel).read_text(encoding="utf-8")
    # A block named without a stated condition is owed by every board.
    conditions = {int(m.group(1)): m.group(2) for m in _CONDITION_RE.finditer(pregates)}
    named = sorted({int(n) for n in _MARKER_RE.findall(pregates)})
    return ManualRoute(
        tapeout=tapeout,
        delegated={gate: conditions.get(gate, ALWAYS) for gate in named},
        blocks=extract_gate_blocks(sibling),
        sibling_conditional=frozenset(
            int(m.group(1))
            for m in _SIBLING_GATE_RE.finditer(sibling)
            if "conditional" in m.group(2)
        ),
    )


def _carries_hv_net(pcb: Path, net_class_map: Path) -> bool:
    """Whether kicad-tools itself resolves an HV net group on *pcb*.

    The same resolution ``kct audit`` and the ``kct readiness`` isolation gate
    start from, so the test does not decide by hand which board is "HV".
    """
    status = check_isolation(PCB.load(str(pcb)), pcb, net_class_map_path=net_class_map)
    return status.hv_present


def _render_isolation_block(block: str, pcb: Path, net_class_map: Path) -> str:
    """Fill in a gate block the way an operator does, with the required inputs only."""
    text = _OPTIONAL_LINE_RE.sub("", block)
    text = _render(text, pcb, pcb.parent / "manufacturing")
    text = text.replace("<net_class_map.json>", str(net_class_map))

    def _value(match: re.Match[str]) -> str:
        flag = match.group(1)
        assert flag in HV_INPUTS, f"the block takes an input this test does not supply: {flag}"
        return f"{flag} {HV_INPUTS[flag]}"

    text = _FLAG_VALUE_RE.sub(_value, text)
    leftover = _PLACEHOLDER_RE.findall(text)
    assert not leftover and "[--" not in text, f"unrendered placeholders: {leftover}\n{text}"
    return text


# ---------------------------------------------------------------------------
# Delegation: which gates the manual route owes (never skips)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("harness", sorted(LAYOUTS))
def test_manual_route_delegates_every_sibling_gate(harness: str, tmp_path: Path) -> None:
    route = install_route(tmp_path, harness)

    # Every block the sibling defines is delegated, and nothing dangles.
    assert set(route.delegated) == set(route.blocks), (
        f"tapeout delegates gates {sorted(route.delegated)} but {SIBLING} defines "
        f"'# sign-off gate N' blocks {sorted(route.blocks)}"
    )
    # ... under the sibling's own condition, not a second opinion.
    conditional = {g for g, when in route.delegated.items() if when != ALWAYS}
    assert conditional == route.sibling_conditional

    assert route.required(hv_board=False) == [1, 2, 3]
    assert route.required(hv_board=True) == [1, 2, 3, 4]


@pytest.mark.parametrize("heading", ["## Tapeout verdict", "## Refusal conditions"])
def test_verdict_and_refusals_carry_the_conditional_gate(heading: str, tmp_path: Path) -> None:
    """The final checklist and the refusal list repeat the condition, in both modes."""
    route = install_route(tmp_path)
    assert route.sibling_conditional, f"{SIBLING} marks no gate conditional"
    section = _section(route.tapeout, heading)
    for gate in sorted(route.sibling_conditional):
        lines = [line for line in section.splitlines() if f"`# sign-off gate {gate}`" in line]
        assert lines, f"{heading!r} never names '# sign-off gate {gate}'"
        for line in lines:
            # Bare-board tapeout is not exempt: isolation is a copper property.
            assert "--assembly" in line and "--pcb-only" in line, line
            assert "skipped" not in line.lower(), line


def test_low_voltage_control_owes_only_the_unconditional_gates(tmp_path: Path) -> None:
    """Board 00 has no HV net, so the route asks for the three gates the e2e runs."""
    route = install_route(tmp_path)
    assert not _carries_hv_net(BOARD_DIR / PCB_NAME, BOARD_DIR / "net_class_map.json")
    assert tuple(route.required(hv_board=False)) == GATES


# ---------------------------------------------------------------------------
# The delegated isolation block on the synthetic HV coupon
# ---------------------------------------------------------------------------


def _coupon(root: Path, gap_mm: float) -> tuple[Path, Path]:
    root.mkdir(parents=True)
    pcb = root / "coupon.kicad_pcb"
    pcb.write_text(board_two_pad_gap_source(gap_mm), encoding="utf-8")
    net_class_map = root / "net_class_map.json"
    net_class_map.write_text(json.dumps({"HV_LINE": {"name": "HV"}}), encoding="utf-8")
    return pcb, net_class_map


@pytest.mark.integration
@pytest.mark.timeout(240)
@pytest.mark.skipif(not has_shapely(), reason="creepage requires shapely")
@pytest.mark.parametrize(("gap_mm", "signs_off"), [(1.3, False), (3.0, True)])
def test_manual_route_honours_the_isolation_verdict_on_an_hv_coupon(
    gap_mm: float, signs_off: bool, tmp_path: Path
) -> None:
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            pytest.fail("tapeout pre-gate prerequisite missing in CI: jq not installed")
        pytest.skip("jq not installed")

    route = install_route(tmp_path / "install")
    pcb, net_class_map = _coupon(tmp_path / "board", gap_mm)

    # The coupon carries an HV net, so the route owes it more than the three
    # gates a low-voltage board gets -- and that extra gate is the audit.
    assert _carries_hv_net(pcb, net_class_map)
    extra = sorted(set(route.required(hv_board=True)) - set(route.required(hv_board=False)))
    assert len(extra) == 1, extra
    block = route.blocks[extra[0]]

    proc = subprocess.run(
        ["bash", "-c", _render_isolation_block(block, pcb, net_class_map)],
        cwd=tmp_path,
        env=_tool_env(),
        capture_output=True,
        text=True,
        timeout=200,
    )
    diag = f"rc={proc.returncode}\nSTDOUT:\n{proc.stdout[-2000:]}\nSTDERR:\n{proc.stderr[-2000:]}"

    isolation = json.loads((pcb.parent / "kct-audit.json").read_text(encoding="utf-8"))["isolation"]
    # The audit ran and measured this board against a supplied requirement,
    # so the block's exit code reflects the coupon and nothing else.
    assert isolation["hv_present"] and isolation["checked"], diag
    assert isolation["threshold_supplied"], diag
    assert not isolation["could_not_verify"], diag
    assert not isolation["mains_suspected_unclassified"], diag
    assert isolation["required_clearance_mm"] == pytest.approx(1.5), diag
    assert isolation["passed"] is signs_off, diag
    # "Each block's exit code is its verdict; a non-zero block is a refusal."
    assert proc.returncode == (0 if signs_off else 1), diag
