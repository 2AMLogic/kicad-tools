"""MCP screenshot tools.

The pipeline lives in :mod:`kicad_tools.screenshot`, which ``kct screenshot``,
the report figure generator and the MCP tool registry import directly. This
module only keeps the older ``kicad_tools.mcp.tools.screenshot`` import path
working.
"""

from kicad_tools.screenshot import screenshot_board, screenshot_schematic

__all__ = ["screenshot_board", "screenshot_schematic"]
