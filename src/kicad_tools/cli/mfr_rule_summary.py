"""Text output shared by the manufacturer rule application commands."""

from kicad_tools.manufacturers import DesignRules
from kicad_tools.manufacturers.project_generator import build_project_rules


def print_apply_rule_summary(rules: DesignRules) -> None:
    """Print the six design-rule rows for the selected manufacturer configuration."""
    print(
        f"  Min clearance:     {rules.min_clearance_mm:.4f} mm ({rules.min_clearance_mil:.1f} mil)"
    )
    print(
        f"  Min trace width:   {rules.min_trace_width_mm:.4f} mm "
        f"({rules.min_trace_width_mil:.1f} mil)"
    )
    print(f"  Min via diameter:  {rules.min_via_diameter_mm:.3f} mm")
    print(f"  Min via drill:     {rules.min_via_drill_mm:.3f} mm")
    # KiCad uses one built-in annular floor for all vias. The .kicad_dru rule
    # and kct check --mfr enforce the standard-via minimum (#3734/#3736).
    project_floor = build_project_rules(rules)["min_via_annular_width"]
    print(
        f"  Min annular ring:  {rules.min_annular_ring_mm:.3f} mm (standard vias; "
        f".kicad_pro floor {project_floor:.3f} mm for micro vias)"
    )
    print(f"  Copper to edge:    {rules.min_copper_to_edge_mm:.3f} mm")
