"""Tests for solder mask and pad dimension DRC rules."""

import json
import math

import pytest

from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from kicad_tools.validate.rules.solder_mask import SolderMaskPadRules

# -- Mock classes ----------------------------------------------------------


class MockSetup:
    """Mock PCB setup with board-level mask clearance."""

    def __init__(self, pad_to_mask_clearance: float = 0.0):
        self.pad_to_mask_clearance = pad_to_mask_clearance


class MockDesignRules:
    """Mock design rules for testing."""

    def __init__(
        self,
        min_solder_mask_clearance_mm: float = 0.05,
        min_pad_size_mm: float = 0.25,
        min_annular_ring_mm: float = 0.15,
    ):
        self.min_solder_mask_clearance_mm = min_solder_mask_clearance_mm
        self.min_pad_size_mm = min_pad_size_mm
        self.min_annular_ring_mm = min_annular_ring_mm


class MockPad:
    """Mock pad for testing."""

    def __init__(
        self,
        number: str = "1",
        type: str = "smd",
        position: tuple[float, float] = (0.0, 0.0),
        size: tuple[float, float] = (1.0, 1.0),
        layers: list[str] | None = None,
        drill: float = 0.0,
        net_name: str = "",
        net_number: int = 0,
        solder_mask_margin: float | None = None,
    ):
        self.number = number
        self.type = type
        self.shape = "oval"
        self.drill_size = None
        self.drill_offset = (0.0, 0.0)
        self.position = position
        self.size = size
        self.layers = ["F.Cu", "F.Paste", "F.Mask"] if layers is None else layers
        self.drill = drill
        self.net_name = net_name
        self.net_number = net_number
        self.solder_mask_margin = solder_mask_margin


class MockFootprint:
    """Mock footprint for testing."""

    def __init__(
        self,
        reference: str = "U1",
        position: tuple[float, float] = (10.0, 20.0),
        layer: str = "F.Cu",
        rotation: float = 0.0,
        pads: list[MockPad] | None = None,
    ):
        self.reference = reference
        self.position = position
        self.layer = layer
        self.rotation = rotation
        self.pads = pads or []


class MockPCB:
    """Mock PCB for testing solder mask rules."""

    def __init__(
        self,
        footprints: list[MockFootprint] | None = None,
        setup: MockSetup | None = None,
    ):
        self.footprints = footprints or []
        self.setup = setup or MockSetup()


# -- Solder Mask Clearance Tests -------------------------------------------


class TestSolderMaskClearance:
    """Tests for solder mask clearance validation."""

    @pytest.mark.parametrize(
        "version, board, footprint, pad, expected_exit",
        [
            (20241229, 0.10, 0.02, None, 2),
            (20241229, 0.02, 0.10, None, 0),
            (20241229, 0.02, None, None, 2),
            (20241229, 0.10, 0.02, 0.10, 0),
            (20241229, 0.10, 0.10, 0.02, 2),
            # A local zero inherits only in older board formats.
            (20221018, 0.10, 0.02, 0, 2),
            (20241229, 0.10, 0.02, 0, 0),
            (20221018, 0.02, 0, None, 2),
            (20241229, 0.02, 0, None, 0),
            # KiCad uses the last of repeated footprint declarations.
            (20241229, 0.02, (0.10, 0.02), None, 2),
            (20241229, 0.02, (0.02, 0.10), None, 0),
            (20241229, 0.02, (0.02, 0.10), 0.02, 2),
            (20241229, 0.02, (0.10, 0.02), 0.10, 0),
            (20221018, 0.02, (0.10, 0), None, 2),
            (20241229, 0.02, (0.10, 0), None, 0),
            (20221018, 0.10, (0, 0.02), None, 2),
        ],
    )
    def test_strict_mask_margin_precedence(
        self, tmp_path, capsys, version, board, footprint, pad, expected_exit
    ):
        """Strict checks use the effective margin of the rotated pad (Issue #12133)."""
        from kicad_tools.cli import check_cmd

        def margin(value):
            values = value if isinstance(value, tuple) else (value,)
            return " ".join(f"(solder_mask_margin {v})" for v in values if v is not None)

        path = tmp_path / "board.kicad_pcb"
        path.write_text(
            f"""(kicad_pcb (version {version}) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (39 "F.Mask" user))
  (setup (pad_to_mask_clearance {board}))
  (footprint "Test" (layer "F.Cu") (at 10 10 90)
    (property "Reference" "U1")
    {margin(footprint)}
    (pad "1" smd rect (at 2 0 90) (size 1 2) (layers "F.Cu" "F.Mask") {margin(pad)})))
"""
        )
        args = ["--mfr", "jlcpcb", "--drc-only", "--only", "solder_mask", "--strict"]
        code = check_cmd.main([str(path), *args, "--format", "json"])
        violations = json.loads(capsys.readouterr().out)["violations"]
        assert code == expected_exit
        if expected_exit == 0:
            assert violations == []
            return

        (warning,) = violations
        assert warning["rule_id"] == "solder_mask_clearance"
        assert warning["severity"] == "warning"
        assert warning["items"] == ["U1-1"]
        assert warning["location"] == pytest.approx([10, 8])
        assert warning["actual_value"] == pytest.approx(0.02)
        assert warning["required_value"] == pytest.approx(0.05)

    @pytest.mark.parametrize(
        "invalid",
        ["unreadable", "nan", "", "0.10 bad", "0.10 0.10", "(value 0.10)", "9" * 310],
        ids=["text", "nan", "empty", "trailing-text", "two-values", "nested", "overflow"],
    )
    def test_unreadable_footprint_margin_uses_live_setup(self, invalid):
        text = f"""(kicad_pcb (setup (pad_to_mask_clearance 0.10))
  (footprint "Test" (layer "F.Cu") (at 10 10)
    (solder_mask_margin {invalid})
    (pad "1" smd rect (at 0 0) (size 1 2) (layers "F.Cu" "F.Mask"))))"""
        pcb = PCB(parse_string(text))
        pcb.setup.pad_to_mask_clearance = 0.02

        (warning,) = SolderMaskPadRules().check(pcb, MockDesignRules()).violations
        assert warning.rule_id == "solder_mask_clearance"
        assert warning.actual_value == pytest.approx(0.02)

    def test_no_violation_with_zero_clearance(self):
        """Zero mask clearance (KiCad default) should not be flagged."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(solder_mask_margin=None),
                    ]
                ),
            ],
            setup=MockSetup(pad_to_mask_clearance=0.0),
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 0

    def test_violation_with_small_per_pad_clearance(self):
        """Per-pad mask clearance below minimum should be flagged."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(solder_mask_margin=0.02),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 1
        assert mask_violations[0].severity == "warning"
        assert mask_violations[0].actual_value == pytest.approx(0.02)
        assert mask_violations[0].required_value == pytest.approx(0.05)

    def test_violation_with_small_board_level_clearance(self):
        """Board-level mask clearance below minimum should be flagged."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(solder_mask_margin=None),
                    ]
                ),
            ],
            setup=MockSetup(pad_to_mask_clearance=0.03),
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 1

    def test_no_violation_with_adequate_clearance(self):
        """Clearance at or above minimum should pass."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(solder_mask_margin=0.05),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 0

    def test_pads_without_mask_layer_skipped(self):
        """Pads without mask layers should not be checked."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(
                            solder_mask_margin=0.01,
                            layers=["F.Cu"],  # No mask layer
                        ),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 0

    def test_per_pad_overrides_board_level(self):
        """Per-pad margin should override board-level setting."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(solder_mask_margin=0.06),  # Above min
                    ]
                ),
            ],
            setup=MockSetup(pad_to_mask_clearance=0.01),  # Below min
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 0


# -- Minimum Pad Size Tests ------------------------------------------------


class TestMinPadSize:
    """Tests for minimum pad size validation."""

    def test_adequate_pad_size_passes(self):
        """Pads at or above minimum should pass."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(size=(0.5, 0.8)),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 0

    def test_undersized_pad_detected(self):
        """Pad with smallest dimension below minimum should be flagged."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(size=(0.2, 0.5)),  # Width 0.2 < 0.25
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 1
        assert pad_violations[0].severity == "error"
        assert pad_violations[0].actual_value == pytest.approx(0.2)
        assert pad_violations[0].required_value == pytest.approx(0.25)
        assert "U1-1" in pad_violations[0].items

    def test_npth_pads_skipped(self):
        """Non-plated through holes should not be checked for size."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(
                            type="np_thru_hole",
                            size=(0.1, 0.1),
                            drill=0.1,
                            layers=["*.Cu"],
                        ),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 0

    def test_multiple_undersized_pads(self):
        """Multiple undersized pads should all be reported."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    reference="C1",
                    pads=[
                        MockPad(number="1", size=(0.15, 0.3)),
                        MockPad(number="2", size=(0.15, 0.3)),
                    ],
                ),
            ],
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 2

    def test_violation_location_is_absolute(self):
        """Violation location should be absolute (footprint + pad position)."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    position=(100.0, 200.0),
                    pads=[
                        MockPad(position=(5.0, 3.0), size=(0.1, 0.1)),
                    ],
                ),
            ],
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 1
        assert pad_violations[0].location == pytest.approx((105.0, 203.0))


# -- Non-Copper Aperture Tests ----------------------------------------------


def _size_violations(pad: MockPad) -> list:
    pcb = MockPCB(footprints=[MockFootprint(pads=[pad])])
    results = SolderMaskPadRules().check(pcb, MockDesignRules(min_pad_size_mm=0.25))
    return [v for v in results.violations if v.rule_id == "min_pad_size"]


class TestMinPadSizeApertures:
    """Issue #11984: stencil and mask apertures are not copper lands."""

    @pytest.mark.parametrize(
        "layers",
        [
            ["F.Paste"],
            ["B.Paste"],
            ["F.Mask"],
            ["B.Mask"],
            ["F.Paste", "F.Mask"],
            ["*.Paste", "*.Mask"],
        ],
    )
    def test_non_copper_aperture_skipped(self, layers):
        assert _size_violations(MockPad(number="", size=(0.2, 0.5), layers=layers)) == []

    @pytest.mark.parametrize(
        "number, layers",
        [
            ("1", ["F.Cu", "F.Paste"]),
            ("1", ["B.Cu", "B.Paste", "B.Mask"]),
            ("1", ["*.Cu", "*.Mask"]),
            ("1", ["F&B.Cu"]),
            ("", ["F.Cu"]),
            ("1", []),
            ("1", ["Mystery.Layer"]),
            ("1", ["F.Paste", "Mystery.Layer"]),
        ],
    )
    def test_copper_or_unknown_layers_still_measured(self, number, layers):
        violations = _size_violations(MockPad(number=number, size=(0.2, 0.5), layers=layers))

        assert len(violations) == 1
        assert violations[0].items == (f"U1-{number}",)

    def test_mask_only_aperture_still_gets_mask_clearance_check(self):
        pad = MockPad(size=(0.2, 0.5), layers=["F.Mask"], solder_mask_margin=0.02)
        pcb = MockPCB(footprints=[MockFootprint(pads=[pad])])

        results = SolderMaskPadRules().check(pcb, MockDesignRules())

        assert [v.rule_id for v in results.violations] == ["solder_mask_clearance"]

    def test_parsed_paste_window_beside_undersized_land(self, tmp_path):
        """The issue's synthetic pair gives one finding, at the copper pad."""
        board = tmp_path / "test.kicad_pcb"
        board.write_text(
            """(kicad_pcb (version 20240108) (generator "test")
  (net 0 "") (net 1 "N")
  (footprint "Test" (layer "F.Cu") (at 10 10)
    (property "Reference" "U1")
    (pad "" smd rect (at 0 0) (size 0.20 0.50) (layers "F.Paste"))
    (pad "1" smd rect (at 2 0) (size 0.20 0.50) (layers "F.Cu" "F.Mask") (net 1 "N"))))
"""
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)

        results = SolderMaskPadRules().check(PCB.load(board), rules)

        violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert [v.items for v in violations] == [("U1-1",)]
        assert violations[0].location == pytest.approx((12.0, 10.0))


# -- Rotation-Correct Location Tests ---------------------------------------


class TestRotatedViolationLocation:
    """Issue #4081: reported violation location must account for rotation.

    The pad position is stored footprint-local; before translating to board
    coordinates it must be rotated by the footprint orientation using KiCad's
    negated-angle convention (core.geometry.rotate_pad_offset, issue #3739).
    A non-cardinal angle (37 deg) is used deliberately to avoid the 90/270
    "test trap" where sign errors can hide.
    """

    @staticmethod
    def _expected_location(
        fp_pos: tuple[float, float],
        pad_local: tuple[float, float],
        rotation_deg: float,
    ) -> tuple[float, float]:
        # Re-derive independently of the implementation under test to make
        # this a genuine regression guard (KiCad negated-angle convention).
        import math

        angle_rad = math.radians(-rotation_deg)
        rx = pad_local[0] * math.cos(angle_rad) - pad_local[1] * math.sin(angle_rad)
        ry = pad_local[0] * math.sin(angle_rad) + pad_local[1] * math.cos(angle_rad)
        return (fp_pos[0] + rx, fp_pos[1] + ry)

    def test_min_pad_size_location_is_rotation_correct(self):
        """min_pad_size violation location accounts for footprint rotation."""
        fp_pos = (100.0, 200.0)
        pad_local = (5.0, 3.0)
        rotation_deg = 37.0

        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    position=fp_pos,
                    rotation=rotation_deg,
                    pads=[
                        MockPad(position=pad_local, size=(0.1, 0.1)),
                    ],
                ),
            ],
        )
        rules = MockDesignRules(min_pad_size_mm=0.25)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 1
        expected = self._expected_location(fp_pos, pad_local, rotation_deg)
        assert pad_violations[0].location == pytest.approx(expected)
        # Sanity: rotation actually moved the reported point away from the
        # naive (unrotated) add, so this test would fail against the old code.
        naive = (fp_pos[0] + pad_local[0], fp_pos[1] + pad_local[1])
        assert pad_violations[0].location != pytest.approx(naive)

    def test_solder_mask_clearance_location_is_rotation_correct(self):
        """solder_mask_clearance violation location accounts for rotation."""
        fp_pos = (100.0, 200.0)
        pad_local = (5.0, 3.0)
        rotation_deg = 37.0

        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    position=fp_pos,
                    rotation=rotation_deg,
                    pads=[
                        MockPad(position=pad_local, solder_mask_margin=0.02),
                    ],
                ),
            ],
        )
        rules = MockDesignRules(min_solder_mask_clearance_mm=0.05)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        mask_violations = [v for v in results.violations if v.rule_id == "solder_mask_clearance"]
        assert len(mask_violations) == 1
        expected = self._expected_location(fp_pos, pad_local, rotation_deg)
        assert mask_violations[0].location == pytest.approx(expected)

    def test_pth_annular_ring_location_is_rotation_correct(self):
        """pth_annular_ring violation location accounts for rotation."""
        fp_pos = (100.0, 200.0)
        pad_local = (5.0, 3.0)
        rotation_deg = 37.0

        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    position=fp_pos,
                    rotation=rotation_deg,
                    pads=[
                        MockPad(
                            position=pad_local,
                            type="thru_hole",
                            size=(1.0, 1.0),
                            drill=0.9,
                            layers=["*.Cu", "*.Mask"],
                            net_name="VCC",
                        ),
                    ],
                ),
            ],
        )
        # annular_ring = (1.0 - 0.9) / 2 = 0.05mm < 0.15mm -> violation
        rules = MockDesignRules(min_annular_ring_mm=0.15)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        ring_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(ring_violations) == 1
        expected = self._expected_location(fp_pos, pad_local, rotation_deg)
        assert ring_violations[0].location == pytest.approx(expected)


# -- PTH Annular Ring Tests ------------------------------------------------


class TestPTHAnnularRing:
    """Tests for PTH pad annular ring validation."""

    @staticmethod
    def _oshpark_rings(pad):
        from kicad_tools.schema.pcb import PCB
        from kicad_tools.sexp import parse_string
        from kicad_tools.validate import DRCChecker

        text = f"""
            (kicad_pcb (version 20240108) (generator pcbnew)
              (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
              (footprint "T" (layer "F.Cu") (at 10 20 90)
                (property "Reference" "J1")
                (pad "1" {pad} (at 2 0) (layers "*.Cu" "*.Mask"))))
        """
        checker = DRCChecker(PCB(parse_string(text)), manufacturer="oshpark", layers=2)
        return [
            v
            for v in checker.check_solder_mask_pads().violations
            if v.rule_id == "pth_annular_ring"
        ]

    @pytest.mark.parametrize(
        "size, ring",
        [("1.0 1.6", 0.05), ("1.3 1.56", 0.08)],  # Short axis, then long axis.
    )
    def test_plated_slot_uses_narrowest_ring(self, size, ring):
        (v,) = self._oshpark_rings(f"thru_hole oval (size {size}) (drill oval 0.9 1.4)")
        assert v.severity == "error"
        assert v.actual_value == pytest.approx(ring)
        assert v.required_value == pytest.approx(0.127)
        assert v.location == pytest.approx((10, 18))
        assert "drill 0.900 x 1.400mm" in v.message

    @pytest.mark.parametrize(
        "pad",
        [
            "thru_hole oval (size 1.2 1.7) (drill oval 0.9 1.4)",
            "np_thru_hole oval (size 1.0 1.6) (drill oval 0.9 1.4)",
            "thru_hole custom (size 1.0 1.6) (drill oval 0.9 1.4)",
        ],
    )
    def test_adequate_nonplated_or_unmeasurable_slot_has_no_error(self, pad):
        assert not self._oshpark_rings(pad)

    @pytest.mark.parametrize(
        "pad, ring",
        [
            ("thru_hole oval (size 1.0 1.6) (drill oval 0.9 1.4 (offset 0.1 0))", -0.05),
            # The bounding estimate would pass this one at 0.2 mm.
            ("thru_hole rect (size 1.4 2.0) (drill 1.0 (offset 0.15 0))", 0.05),
        ],
    )
    def test_offset_drill_is_graded_on_the_true_copper(self, pad, ring):
        """Issue #11903: every manufacturer sees the ring the offset leaves."""
        (v,) = self._oshpark_rings(pad)
        assert v.actual_value == pytest.approx(ring)

    def test_chamfer_can_limit_the_ring(self):
        pad = "thru_hole roundrect (size 1.6 1.6) (drill 1.0) (roundrect_rratio 0.1)"
        assert not self._oshpark_rings(pad)
        (v,) = self._oshpark_rings(pad + " (chamfer_ratio 0.5) (chamfer top_left)")
        assert v.severity == "error"
        assert v.actual_value == pytest.approx(0.0657, abs=0.00005)
        assert "at a chamfered corner" in v.message

    def test_malformed_size_does_not_pass(self):
        pad = MockPad(type="thru_hole", size=(1.6, math.nan), drill=1.0)
        pcb = MockPCB(footprints=[MockFootprint(pads=[pad])])
        (v,) = SolderMaskPadRules().check(pcb, MockDesignRules()).violations
        assert v.rule_id == "pth_annular_ring"
        assert math.isnan(v.actual_value)

    def test_custom_pad_keeps_round_drill_bounding_ring(self):
        (v,) = self._oshpark_rings("thru_hole custom (size 1.1 1.6) (drill 1.0)")
        assert v.actual_value == pytest.approx(0.05)

    @pytest.mark.parametrize("manufacturer", ["jlcpcb", "jlcpcb-tier1"])
    @pytest.mark.parametrize(
        "layers,copper,minimum", [(2, 1, 0.18), (4, 1, 0.15), (2, 2, 0.254), (4, 2, 0.254)]
    )
    def test_component_ring_uses_layer_specific_floor(self, manufacturer, layers, copper, minimum):
        from kicad_tools.manufacturers import get_profile
        from kicad_tools.manufacturers.dru_generator import generate_dru

        rules = get_profile(manufacturer).get_design_rules(layers=layers, copper_oz=copper)
        assert rules.min_pth_annular_ring_mm == minimum
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(
                            type="thru_hole",
                            size=(0.7, 0.7),
                            drill=0.4,
                            layers=["*.Cu", "*.Mask"],
                            net_name="USB_DP",
                        )
                    ]
                )
            ]
        )
        violations = SolderMaskPadRules().check(pcb, rules).violations
        rings = [v for v in violations if v.rule_id == "pth_annular_ring"]
        assert bool(rings) == (minimum > 0.15)
        dru = generate_dru(rules)
        assert "PTH Annular Ring" in dru
        assert (
            f"(condition \"A.Type == 'pad'\")\n  (constraint annular_width (min {minimum}mm))"
            in dru
        )
        assert f"(constraint annular_width (min {rules.min_annular_ring_mm}mm))" in dru

    def test_exact_minimum_ring_survives_floating_point_rounding(self):
        # GCT USB4085: (0.70 - 0.40)/2 is 0.14999999999999997 in Python.
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(
                            type="thru_hole",
                            size=(0.7, 0.7),
                            drill=0.4,
                            layers=["*.Cu", "*.Mask"],
                            net_name="USB_DP",
                        )
                    ]
                )
            ]
        )
        results = SolderMaskPadRules().check(pcb, MockDesignRules(min_annular_ring_mm=0.15))
        assert not [v for v in results.violations if v.rule_id == "pth_annular_ring"]

    def test_adequate_annular_ring_passes(self):
        """Through-hole pad with adequate ring should pass."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(
                            type="thru_hole",
                            size=(1.8, 1.8),
                            drill=1.0,
                            layers=["*.Cu", "*.Mask"],
                            net_name="VCC",
                        ),
                    ]
                ),
            ],
        )
        # annular_ring = (1.8 - 1.0) / 2 = 0.4mm > 0.15mm
        rules = MockDesignRules(min_annular_ring_mm=0.15)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pth_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(pth_violations) == 0

    def test_undersized_annular_ring_detected(self):
        """Through-hole pad with thin ring should be flagged."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    reference="R1",
                    pads=[
                        MockPad(
                            type="thru_hole",
                            size=(1.1, 1.1),
                            drill=1.0,
                            layers=["*.Cu", "*.Mask"],
                            net_name="GND",
                        ),
                    ],
                ),
            ],
        )
        # annular_ring = (1.1 - 1.0) / 2 = 0.05mm < 0.15mm
        rules = MockDesignRules(min_annular_ring_mm=0.15)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pth_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(pth_violations) == 1
        assert pth_violations[0].severity == "error"
        assert pth_violations[0].actual_value == pytest.approx(0.05)
        assert pth_violations[0].required_value == pytest.approx(0.15)
        assert "R1-1" in pth_violations[0].items
        assert "GND" in pth_violations[0].items

    def test_smd_pads_not_checked_for_annular_ring(self):
        """SMD pads should not be checked for annular ring."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(type="smd", size=(0.5, 0.5)),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_annular_ring_mm=0.15)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pth_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(pth_violations) == 0

    def test_oval_pad_uses_smallest_dimension(self):
        """Oval pad should use smallest dimension for annular ring."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    reference="J1",
                    pads=[
                        MockPad(
                            type="thru_hole",
                            size=(2.0, 1.2),  # Oval pad
                            drill=1.0,
                            layers=["*.Cu", "*.Mask"],
                            net_name="SIG",
                        ),
                    ],
                ),
            ],
        )
        # annular_ring = (min(2.0, 1.2) - 1.0) / 2 = (1.2 - 1.0) / 2 = 0.1mm
        rules = MockDesignRules(min_annular_ring_mm=0.15)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pth_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(pth_violations) == 1
        assert pth_violations[0].actual_value == pytest.approx(0.1)

    def test_no_drill_skipped(self):
        """Through-hole pad with no drill should be skipped."""
        pcb = MockPCB(
            footprints=[
                MockFootprint(
                    pads=[
                        MockPad(type="thru_hole", size=(1.0, 1.0), drill=0.0),
                    ]
                ),
            ],
        )
        rules = MockDesignRules(min_annular_ring_mm=0.15)
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)

        pth_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(pth_violations) == 0


# -- Rules Metadata Tests --------------------------------------------------


class TestSolderMaskPadRulesMetadata:
    """Test SolderMaskPadRules class metadata."""

    def test_rule_id(self):
        rule = SolderMaskPadRules()
        assert rule.rule_id == "solder_mask_pad"

    def test_rule_name(self):
        rule = SolderMaskPadRules()
        assert rule.name == "Solder Mask & Pad Rules"

    def test_rules_checked_count(self):
        """Should report 3 rule categories."""
        pcb = MockPCB()
        rules = MockDesignRules()
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)
        assert results.rules_checked == 3

    def test_empty_pcb_no_violations(self):
        """Empty PCB should produce no violations."""
        pcb = MockPCB()
        rules = MockDesignRules()
        rule = SolderMaskPadRules()

        results = rule.check(pcb, rules)
        assert len(results.violations) == 0


# -- Integration Test -------------------------------------------------------


class TestSolderMaskPadIntegration:
    """Integration test with DRCChecker."""

    def test_check_all_includes_solder_mask_rules(self):
        """Verify check_all() includes solder mask/pad rules in results."""
        from kicad_tools.schema.pcb import PCB, Footprint, Pad
        from kicad_tools.sexp import SExp
        from kicad_tools.validate import DRCChecker

        sexp = SExp(name="kicad_pcb")
        pcb = PCB(sexp)

        # Add a footprint with an undersized pad
        fp = Footprint(
            name="TestFP",
            layer="F.Cu",
            position=(10.0, 20.0),
            rotation=0.0,
            reference="C1",
            value="100nF",
            pads=[
                Pad(
                    number="1",
                    type="smd",
                    shape="roundrect",
                    position=(0.0, 0.0),
                    size=(0.15, 0.3),  # Width below 0.25mm min
                    layers=["F.Cu", "F.Paste", "F.Mask"],
                ),
            ],
        )
        pcb._footprints.append(fp)

        checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=2)
        results = checker.check_all()

        # Should find the undersized pad
        pad_violations = [v for v in results.violations if v.rule_id == "min_pad_size"]
        assert len(pad_violations) == 1

        # rules_checked should include solder_mask_pad (3 rules)
        assert results.rules_checked >= 3

    def test_check_solder_mask_pads_method(self):
        """Verify DRCChecker.check_solder_mask_pads() works standalone."""
        from kicad_tools.schema.pcb import PCB, Footprint, Pad
        from kicad_tools.sexp import SExp
        from kicad_tools.validate import DRCChecker

        sexp = SExp(name="kicad_pcb")
        pcb = PCB(sexp)

        fp = Footprint(
            name="TestFP",
            layer="F.Cu",
            position=(0.0, 0.0),
            rotation=0.0,
            reference="R1",
            value="10k",
            pads=[
                Pad(
                    number="1",
                    type="thru_hole",
                    shape="circle",
                    position=(0.0, 0.0),
                    size=(1.1, 1.1),
                    layers=["*.Cu", "*.Mask"],
                    drill=1.0,
                    net_name="NET1",
                ),
            ],
        )
        pcb._footprints.append(fp)

        checker = DRCChecker(pcb, manufacturer="jlcpcb", layers=2)
        results = checker.check_solder_mask_pads()

        # PTH annular ring = (1.1 - 1.0) / 2 = 0.05 < 0.15
        pth_violations = [v for v in results.violations if v.rule_id == "pth_annular_ring"]
        assert len(pth_violations) == 1
        assert results.rules_checked == 3
