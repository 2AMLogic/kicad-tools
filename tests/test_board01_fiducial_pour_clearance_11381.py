"""Board 01's fiducials hold the GND pour off their mask openings (Issue #11381).

``boards/01-voltage-divider/generate_design.py`` Step 5.62 runs
``_set_fiducial_pour_clearance`` between ``kct pcb add-fiducials`` and the
final native zone refill.  The stock ``Fiducial_1mm_Mask2mm`` pad carries a
0.5 mm solder-mask margin and a 0.6 mm local clearance, so the pour around it
stopped 0.10 mm from the mask opening -- inside the 0.15 mm JLCPCB
``mask_to_copper`` warning band -- and the shipped board carried three
``mask_to_copper`` warnings, disclosed as ``known_issues`` advisories since
#11373.  The same rule board 00 applies (#10448) widens each pad's clearance
so the pour void reaches the copper-free radius ``kct pcb add-fiducials``
itself keeps around a fiducial; the advisories are dropped with the fix.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD_DIR = REPO_ROOT / "boards" / "01-voltage-divider"
OUTPUT = BOARD_DIR / "output"
ROUTED_PCB = OUTPUT / "voltage_divider_routed.kicad_pcb"
RECIPE_CLEARANCE = "(clearance 1.5)"
STOCK_CLEARANCE = "(clearance 0.6)"


def _generator() -> dict:
    spec = importlib.util.spec_from_file_location(
        "board01_generate_design_11381", BOARD_DIR / "generate_design.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return vars(module)


def _fiducial_pads(pcb_path: Path) -> list[dict]:
    """Each fiducial pad's centre, radius, mask margin and clearance on ``pcb_path``."""
    from kicad_tools.sexp import parse_file

    pads: list[dict] = []
    for fp in parse_file(pcb_path).find_all("footprint"):
        if not (fp.get_string(0) or "").rsplit(":", 1)[-1].startswith("Fiducial"):
            continue
        at = fp.find("at")
        for pad in fp.find_all("pad"):
            size = pad.find("size")
            clearance = pad.find("clearance")
            pads.append(
                {
                    "centre": (at.get_float(0), at.get_float(1)),
                    "radius": max(size.get_float(0), size.get_float(1)) / 2,
                    "margin": pad.find("solder_mask_margin").get_float(0),
                    "clearance": clearance.get_float(0) if clearance is not None else None,
                }
            )
    return pads


def _front_pours(pcb_path: Path) -> list:
    """The saved F.Cu GND fill polygons (the fiducial pads are front-only SMD)."""
    from shapely.geometry import Polygon

    from kicad_tools.sexp import parse_file

    pours = []
    for zone in parse_file(pcb_path).find_all("zone"):
        if zone.find("net").get_string(0) != "GND":
            continue
        layers = zone.find("layer") or zone.find("layers")
        if "F.Cu" not in [c.value for c in layers.children if c.is_atom]:
            continue
        for filled in zone.find_all("filled_polygon"):
            pours.append(
                Polygon(
                    [(xy.get_float(0), xy.get_float(1)) for xy in filled.find("pts").find_all("xy")]
                )
            )
    return pours


class TestBoard01FiducialPourClearance:
    """Issue #11381: the GND pour keeps off each fiducial's mask opening."""

    def test_committed_web_clears_the_jlcpcb_warning_band(self) -> None:
        """Each pad clearance leaves more than the 0.15 mm band beyond its opening."""
        from kicad_tools.validate.mask_copper import _JLCPCB_MASK_COPPER_POLICY

        fiducials = _fiducial_pads(ROUTED_PCB)
        assert len(fiducials) == 3
        band = _JLCPCB_MASK_COPPER_POLICY.warning_clearance_mm
        assert all(fid["clearance"] is not None for fid in fiducials), fiducials
        assert all(fid["clearance"] - fid["margin"] > band for fid in fiducials), fiducials

    def test_committed_board_carries_no_mask_to_copper_finding(self) -> None:
        """The shipped readiness evidence records a clean ``kct check`` and no advisory."""
        import json

        readiness = json.loads((OUTPUT / "readiness.json").read_text())
        # ``kct readiness`` omits the key entirely once no issue is recorded.
        assert readiness.get("known_issues", []) == [], readiness.get("known_issues")
        report = json.loads((OUTPUT / "readiness" / "kct-check.json").read_text())
        flagged = [
            v["rule_id"]
            for v in report["violations"]
            if v["rule_id"] == "mask_to_copper" and v["severity"] in ("warning", "error")
        ]
        assert flagged == [], flagged
        assert report["summary"]["warnings"] == 0, report["summary"]

    def test_saved_pour_holds_that_distance(self) -> None:
        """The saved F.Cu GND fill is as far from each opening as the pad clearance says."""
        from shapely.geometry import Point

        pours = _front_pours(ROUTED_PCB)
        assert pours
        for fid in _fiducial_pads(ROUTED_PCB):
            opening = Point(fid["centre"]).buffer(fid["radius"] + fid["margin"], 256)
            distance = min(pour.distance(opening) for pour in pours)
            assert distance == pytest.approx(fid["clearance"] - fid["margin"], abs=0.01)

    def test_recipe_sets_the_clearance_and_is_idempotent(self, tmp_path: Path) -> None:
        """The committed pads already carry the recipe's clearance; a narrowed pad is restored."""
        gen = _generator()
        staged = tmp_path / ROUTED_PCB.name
        staged.write_bytes(ROUTED_PCB.read_bytes())
        gen["_set_fiducial_pour_clearance"](staged)
        assert staged.read_bytes() == ROUTED_PCB.read_bytes()

        text = ROUTED_PCB.read_text()
        assert text.count(RECIPE_CLEARANCE) == 3
        narrowed = text.replace(RECIPE_CLEARANCE, STOCK_CLEARANCE, 1)
        assert narrowed != text
        staged.write_text(narrowed)
        gen["_set_fiducial_pour_clearance"](staged)
        assert staged.read_bytes() == ROUTED_PCB.read_bytes()

    def test_recipe_widens_the_stock_pad(self, tmp_path: Path) -> None:
        """A board fresh from ``add-fiducials`` gets the stock 0.6 mm pads widened to the void radius."""
        from kicad_tools.cli.pcb_add_fiducials import DEFAULT_KEEPOUT_MM

        gen = _generator()
        staged = tmp_path / ROUTED_PCB.name
        staged.write_text(ROUTED_PCB.read_text().replace(RECIPE_CLEARANCE, STOCK_CLEARANCE))
        gen["_set_fiducial_pour_clearance"](staged)
        for fid in _fiducial_pads(staged):
            assert fid["clearance"] == pytest.approx(
                round(DEFAULT_KEEPOUT_MM - fid["radius"], 3)
            ), fid

    def test_recipe_refuses_a_board_without_a_fiducial(self, tmp_path: Path) -> None:
        """No fiducial to widen is an error, never a silent pass."""
        gen = _generator()
        staged = tmp_path / ROUTED_PCB.name
        staged.write_text(
            ROUTED_PCB.read_text().replace("Fiducial:Fiducial_1mm_Mask2mm", "Test:Pad")
        )
        with pytest.raises(ValueError, match="no fiducial footprint"):
            gen["_set_fiducial_pour_clearance"](staged)


def test_shipped_package_drops_the_11381_advisory() -> None:
    """No ``known-issues.json`` ships: the readiness record binds no known issue."""
    assert not (OUTPUT / "readiness" / "known-issues.json").exists()
