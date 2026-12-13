"""Board 04's staircase compressor judges its replacements under the board's mask policy (Issue #10760).

``compress_staircases`` built its ``RedundantCopperRule`` bare, so the rule's
mask gate ran at the 0 mm default while the board's reviewed gate judges
``mask_to_copper`` under the ``jlcpcb-tier1`` policy (0.090 mm clearance, 0.150
mm warning distance).  On the failing Linux regen of Issue #10740 the rule
accepted a USER_LED replacement, ``(35.2, 25.4) (35.3, 25.4) (48.15, 12.55)``,
whose long diagonal crosses the band beside U2/25's opening, and the native
pass then measured that copper at 0.0000 mm against 0.090 mm.  #10753 keeps the
chain whole, so the recipe no longer selects it; the compressor still ran
unconfigured.

The compressor uses the rule returned by the gate's factory
(``DRCChecker.redundant_copper_rule``) in the shared repair planner.  These
tests replay the exact chain and candidate on a copy of the committed board:
the configured rule rejects the replacement at U2/25, the legitimate D1/2 entry
of the same segment still passes, and a policy with no distance lays the copper
again -- the zero-clearance comparison that demonstrates the regression.  No
native toolchain is needed: everything measured here is the rule's own model,
which Issue #10760's audit found to agree with the plotted assessment on both
pads at 0.090 mm.
"""

from __future__ import annotations

import runpy
import shutil
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD = REPO_ROOT / "boards" / "04-stm32-devboard"
RECIPE = BOARD / "generate_design.py"
ROUTED = BOARD / "output" / "stm32_devboard_routed.kicad_pcb"

#: The reviewed path the committed board carries (``repair_bypass_mask_escapes``).
_COMMITTED_HEAD = (
    ((35.1625, 24.75), (36.25, 24.75)),
    ((36.25, 24.75), (36.55, 24.45)),
    ((36.55, 24.45), (36.55, 24.15)),
    ((36.55, 24.15), (45.95, 14.75)),
    ((45.95, 14.75), (45.95, 12.0)),
)
#: The escape off U2/25 and the entry into D1/1 that ``kct route`` emits
#: (``_MASK_ESCAPE_PATHS`` in manufacturing_process.py), board-relative mm.
_UPSTREAM_STUB = ((35.1625, 24.75), (35.1625, 25.45), (35.2, 25.4125))
_DOWNSTREAM_STUB = ((45.95, 14.65), (45.95, 12.0))
#: The failing build's chain: the run's three inner pieces, which the current
#: rule still cuts where the stubs hold it by copper alone (#10753's control).
_CHAIN_POINTS = ((35.2, 25.4), (35.95, 24.65), (36.05, 24.65), (45.95, 14.75))
#: The replacement the bare rule accepted for it.
_OFFENDING = [(35.2, 25.4), (35.3, 25.4), (45.95, 14.75)]
_WIDTH = 0.2
_LED_NET = "/USER_LED"
#: Pad centres of the two same-net openings on ``/USER_LED``.
_PAD_CENTRES = {"U2/25": (35.1625, 24.75), "D1/1": (45.95, 12.0)}


@pytest.fixture(scope="module")
def recipe() -> dict:
    return runpy.run_path(str(RECIPE), run_name="recipe_10760")


def _q(point) -> tuple[float, float]:
    return (round(point[0], 4), round(point[1], 4))


def _ends(segment) -> tuple[tuple[float, float], tuple[float, float]]:
    a, b = _q(segment.start), _q(segment.end)
    return (a, b) if a <= b else (b, a)


def _legs(points):
    return [tuple(sorted((a, b))) for a, b in zip(points, points[1:], strict=False)]


def _user_led(pcb) -> list:
    return [segment for segment in pcb.segments if segment.net_name == _LED_NET]


def _stage_cut_chain(path: Path) -> None:
    """The committed board with USER_LED's inner run cut loose at both ends."""
    from kicad_tools.schema.pcb import PCB

    shutil.copy2(ROUTED, path)
    pcb = PCB.load(path)
    committed_head = {tuple(sorted((a, b))) for a, b in _COMMITTED_HEAD}
    original = [s for s in _user_led(pcb) if _ends(s) in committed_head]
    assert {_ends(s) for s in original} == committed_head
    pcb.remove_segments(original)
    for run in (_UPSTREAM_STUB, _CHAIN_POINTS, _DOWNSTREAM_STUB):
        for a, b in zip(run, run[1:], strict=False):
            pcb.add_trace(a, b, width=_WIDTH, layer="F.Cu", net=_LED_NET)
    pcb.save(path)


def _chain(pcb) -> list:
    """The three inner pieces as ``(segment, from, to)`` steps, in walk order."""
    by_ends = {_ends(segment): segment for segment in _user_led(pcb)}
    return [
        (by_ends[tuple(sorted((a, b)))], a, b)
        for a, b in zip(_CHAIN_POINTS, _CHAIN_POINTS[1:], strict=False)
    ]


def _configured_rule(recipe: dict, pcb):
    """The rule exactly as ``compress_staircases`` builds it, bound to ``pcb``."""
    rules = recipe["_reviewed_design_rules"]()
    rule = recipe["_staircase_rule"](pcb, rules)
    rule.bind(pcb, rules)
    return rule


def _own_zones(rule, net: int) -> dict[str, object]:
    """The chain's net's two mask zones on the front, by pad."""
    from shapely.geometry import Point

    zones = {}
    for zone in rule._mask_zones("F.Mask"):
        if zone.net != net:
            continue
        for name, centre in _PAD_CENTRES.items():
            if zone.copper.contains(Point(*centre)):
                zones[name] = zone
    assert set(zones) == set(_PAD_CENTRES), sorted(zones)
    return zones


def _results():
    from kicad_tools.validate.violations import DRCResults

    return DRCResults()


def test_the_gate_mask_policy_configures_the_compressor_rule(recipe) -> None:
    """The compressor's rule is the reviewed gate's rule, warning distance included."""
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.checker import DRCChecker
    from kicad_tools.validate.mask_copper import default_request_for_manufacturer

    pcb = PCB.load(ROUTED)
    rules = recipe["_reviewed_design_rules"]()
    rule = recipe["_staircase_rule"](pcb, rules)

    gate = DRCChecker(pcb, "jlcpcb-tier1", layers=2, warn_on_inactive_skew_rules=False)
    gate.design_rules = rules
    gate_rule = gate.redundant_copper_rule()
    policy = default_request_for_manufacturer("jlcpcb-tier1").policy
    assert (policy.clearance_mm, policy.warning_clearance_mm) == (0.09, 0.15)
    # The gate's rule takes the strictest of the two distances; so does the compressor's.
    assert rule.mask_clearance_mm == gate_rule.mask_clearance_mm == 0.15
    assert rule._gap_mm == gate_rule._gap_mm is None
    assert rule._gap_policy == gate_rule._gap_policy is None
    assert rule._prove_pour_stubs == gate_rule._prove_pour_stubs is False
    # The paid-drill rules stay the rule's electrical spacing rules.
    assert rules.min_via_drill_mm == 0.15 and rules.min_annular_ring_mm == 0.075


@pytest.mark.parametrize(
    ("clearance_mm", "warning_clearance_mm", "expected_mm"),
    [
        (0.09, 0.15, 0.15),  # the shipped policy: the gate's strictest distance
        (0.2, None, 0.2),  # a changed clearance reaches the rule
        (0.09, 0.3, 0.3),  # so does a changed warning distance
        (0.0, None, 0.0),  # no policy distance: the bare rule's default
    ],
    ids=["shipped", "changed-clearance", "changed-warning", "no-distance"],
)
def test_a_changed_mask_policy_reaches_the_compressor_rule(
    recipe, monkeypatch, clearance_mm, warning_clearance_mm, expected_mm
) -> None:
    """The exclusion distance is read from the manufacturer policy, never pinned."""
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate import mask_copper
    from kicad_tools.validate.mask_copper import MaskCopperPolicy

    monkeypatch.setattr(
        mask_copper,
        "_JLCPCB_MASK_COPPER_POLICY",
        MaskCopperPolicy(
            clearance_mm=clearance_mm,
            warning_clearance_mm=warning_clearance_mm,
            source="test",
            process="test",
            revision="test",
        ),
    )
    rules = recipe["_reviewed_design_rules"]()
    rule = recipe["_staircase_rule"](PCB.load(ROUTED), rules)
    assert rule.mask_clearance_mm == pytest.approx(expected_mm)


def test_the_u2_25_crossing_is_rejected_and_the_d1_2_entry_kept(recipe, tmp_path: Path) -> None:
    """The replayed candidate: refused at U2/25, still an entry at D1/2, laid at 0 mm."""
    from kicad_tools.drc.repair_redundant_copper import RedundantCopperRepairer
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.rules.redundant_copper import RedundantCopperRule

    staged = tmp_path / "cut.kicad_pcb"
    _stage_cut_chain(staged)
    pcb = PCB.load(staged)
    chain = _chain(pcb)
    net = chain[0][0].net_number

    rule = _configured_rule(recipe, pcb)
    assert rule.mask_clearance_mm == 0.15
    zones = _own_zones(rule, net)

    # The long diagonal is clear of D1/1 (whose straight centerline entry passes)
    # and crosses the exposed band beside U2/25.
    assert rule._own_pad_entry(zones["D1/1"], _OFFENDING, _WIDTH) is True
    assert rule._own_pad_entry(zones["D1/1"], list(_DOWNSTREAM_STUB), _WIDTH) is True
    assert rule._own_pad_entry(zones["U2/25"], _OFFENDING, _WIDTH) is False
    assert rule._mask_clear(_OFFENDING, chain, "F.Cu", _WIDTH, net) is False
    terminals = tuple(shape for _centre, shape in rule._terminal_shapes(net, "F.Cu"))
    assert rule.shortcut_reason(chain, _OFFENDING, terminals, _WIDTH) == "new_copper_in_mask_zone"
    assert rule._report_staircase(chain, _LED_NET, "F.Cu", _results(), terminals) is False

    # Zero-clearance comparison: the bare rule reports the chain and lays the copper.
    bare = RedundantCopperRule()
    bare.bind(pcb, recipe["_reviewed_design_rules"]())
    assert bare.mask_clearance_mm == 0.0
    assert bare._mask_clear(_OFFENDING, chain, "F.Cu", _WIDTH, net) is True
    assert bare._report_staircase(chain, _LED_NET, "F.Cu", _results(), terminals) is True

    # Inspect the actual edits the board recipe would write under each policy.
    rules = recipe["_reviewed_design_rules"]()
    for candidate_rule, expected_legs in ((rule, []), (bare, [sorted(_legs(_OFFENDING))])):
        repairer = RedundantCopperRepairer(staged, rule=candidate_rule, design_rules=rules)
        findings = candidate_rule.check(repairer.pcb, rules).violations
        plan = repairer.plan(findings, rule_ids=frozenset({"redundant_copper_staircase"}))
        assert not plan.unrepaired
        edits = [edit for edit in plan.edits if edit.net_name == _LED_NET]
        assert all(edit.layer == "F.Cu" and edit.width == _WIDTH for edit in edits)
        assert [
            sorted(_legs([_q(point) for point in edit.legs])) for edit in edits
        ] == expected_legs


def test_compress_staircases_leaves_the_u2_25_crossing_alone(
    recipe, tmp_path: Path, capsys
) -> None:
    """End to end: under the board's policy the compressor never lays the U2/25 diagonal."""
    from kicad_tools.schema.pcb import PCB

    staged = tmp_path / "cut.kicad_pcb"
    _stage_cut_chain(staged)
    before = sorted(_ends(segment) for segment in _user_led(PCB.load(staged)))

    recipe["compress_staircases"](staged)  # its verdict also covers the board's other chains

    out = capsys.readouterr().out
    assert "Mask-to-copper policy clearance: 0.150 mm" in out
    assert f"[{_LED_NET}]" not in out  # not reported, so never proposed
    assert sorted(_ends(segment) for segment in _user_led(PCB.load(staged))) == before


def test_compress_staircases_lays_the_u2_25_crossing_at_zero_clearance(
    recipe, tmp_path: Path, monkeypatch, capsys
) -> None:
    """The regression through the same configuration path: a policy with no distance lays
    ``(35.2, 25.4) (35.3, 25.4) (48.15, 12.55)``, the failing build's replacement."""
    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate import mask_copper
    from kicad_tools.validate.mask_copper import MaskCopperPolicy

    monkeypatch.setattr(
        mask_copper,
        "_JLCPCB_MASK_COPPER_POLICY",
        MaskCopperPolicy(clearance_mm=0.0, source="test", process="test", revision="test"),
    )
    staged = tmp_path / "cut.kicad_pcb"
    _stage_cut_chain(staged)
    before = {_ends(segment) for segment in _user_led(PCB.load(staged))}

    recipe["compress_staircases"](staged)  # its verdict also covers the board's other chains

    out = capsys.readouterr().out
    assert "Mask-to-copper policy clearance: 0.000 mm" in out
    assert f"[{_LED_NET}] on F.Cu: 3 -> 2 segments at 0.2 mm" in out
    after = {_ends(segment) for segment in _user_led(PCB.load(staged))}
    assert sorted(before - after) == sorted(_legs(_CHAIN_POINTS))
    assert sorted(after - before) == sorted(_legs(_OFFENDING))
