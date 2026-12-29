"""Each distance check of ``Grid3D::validate_route``, just either side of the rule.

Issue #11949.  Group 13's corpus and named-fixture rows are hard gates
(``report.REFINEMENT_GATED_GROUPS``), but their gaps are not placed to catch a
small arithmetic error.  Each item here names one distance check, drives it at
kicad-cli's own clearance on the :mod:`tests.conformance.boundary` board, and
asserts both that the verdict matches KiCad and that the rejection came from
the named branch -- so an item cannot pass because a different check answered.

No item carries the ``consumer`` marker: these are merge gates.
"""

from __future__ import annotations

import dataclasses

import pytest

from tests.conformance.adapters._support import PairContext, pair_contexts
from tests.conformance.adapters.grid_cpp import GridCppAdapter
from tests.conformance.board import write_case
from tests.conformance.boundary import (
    GEOMETRIES,
    OFFSET_MM,
    SIDES,
    build_boundary_case,
    pair_key,
)
from tests.conformance.conftest import requires_cpp, requires_kicad_cli
from tests.conformance.generator import SegmentSpec, ViaSpec
from tests.conformance.oracle import OracleResult, run_oracle

# check name -> (board geometry, candidate is inserted second in which order,
# the ``ValidationResult.violation_type`` that branch reports)
_CHECKS: dict[str, tuple[str, bool, int]] = {
    "seg-seg": ("seg-seg", False, 2),
    "seg-via": ("seg-via", False, 3),  # candidate segment vs stored via
    "via-seg": ("seg-via", True, 4),  # candidate via vs stored segment
    "via-via": ("via-via", False, 5),
    "seg-pad-rect": ("pad-seg-rect", False, 1),
    "seg-pad-circle": ("pad-seg-circle", False, 1),
    "via-pad-rect": ("pad-via-rect", False, 8),
    "via-pad-circle": ("pad-via-circle", False, 8),
}


@pytest.fixture(scope="module")
def truth(tmp_path_factory: pytest.TempPathFactory) -> OracleResult:
    """One kicad-cli run over the board, shared by every check."""
    directory = tmp_path_factory.mktemp("commit-gate-boundary")
    board = write_case(build_boundary_case(), directory)
    return run_oracle(board.pcb_path, refill=False, work_dir=directory)


def _context(geometry: str, side: str, reverse: bool) -> PairContext:
    """The named pair, optionally in the segment-first insertion order."""
    nets = frozenset(pair_key(geometry, side))
    (context,) = [c for c in pair_contexts(build_boundary_case()) if c.pair.nets == nets]
    if not reverse:
        return context
    assert isinstance(context.existing, ViaSpec) and isinstance(context.candidate, SegmentSpec)
    return dataclasses.replace(context, existing=context.candidate, candidate=context.existing)


def test_every_board_geometry_is_checked() -> None:
    assert {geometry for geometry, _, _ in _CHECKS.values()} == set(GEOMETRIES)
    assert OFFSET_MM < 0.01, "the gate must catch a 0.01 mm error (Issue #11949)"


@requires_kicad_cli
def test_kicad_cli_flags_exactly_the_below_pairs(truth: OracleResult) -> None:
    """The control: without it an all-clean oracle would make the gate vacuous."""
    assert not truth.dropped, truth.dropped
    expected = {frozenset(pair_key(geometry, "below")) for geometry in GEOMETRIES}
    assert {v.nets for v in truth.without_zones()} == expected, truth.describe()


@requires_cpp
@requires_kicad_cli
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("check", _CHECKS)
def test_validate_route_agrees_with_kicad_cli_at_the_threshold(
    check: str, side: str, truth: OracleResult
) -> None:
    geometry, reverse, violation_type = _CHECKS[check]
    context = _context(geometry, side, reverse)
    flagged = context.pair.nets in {v.nets for v in truth.without_zones()}
    assert flagged is (side == "below"), truth.describe()

    got = GridCppAdapter().violation_at_project_rules(build_boundary_case(), context)

    expected = violation_type if flagged else None
    assert got == expected, (
        f"validate_route {check} at a {context.pair.target_gap_mm:.3f} mm gap "
        f"(requirement {context.pair.required_mm:.3f} mm): kicad-cli "
        f"{'flags' if flagged else 'finds clean'} the pair, expected violation_type "
        f"{expected}, got {got}"
    )
