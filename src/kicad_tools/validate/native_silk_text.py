"""Per-item printed geometry for silk text, text boxes, tables and footprint fields.

The native worker only uses the public pcbnew API and the standard library.
The public item and glyph geometry preserves blank space inside a text box.
KiCad's native table DRC measures table borders. The manufactured legend
also includes the printed text of each visible cell.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kicad_tools.schema.pcb import PCB
    from kicad_tools.sexp.parser import SExp

#: Printed-text item kinds, as :func:`text_keepout_shapes` reports them.
TEXT_KINDS = frozenset({"text", "text box", "table"})

#: Fields the other silk rules name ``"<ref> (reference)"`` and ``"<ref> (value)"``.
REFERENCE_FIELDS = frozenset({"Reference", "Value"})


def _is_hidden(node: SExp) -> bool:
    """Whether KiCad hides this text item from plotted silkscreen.

    KiCad honours item-level and effects-level ``hide`` tokens on footprint
    fields (``property``) and legacy ``fp_text`` items, while ``gr_text``,
    ``gr_text_box``, ``fp_text_box``, and ``table`` are always plotted
    regardless of ``(effects ... (hide yes))``.
    """
    from kicad_tools.schema.pcb import _sexp_text_hidden

    if node.name in ("fp_text", "property"):
        return _sexp_text_hidden(node, prefix=2)
    return False


def _source_items(pcb: PCB, tree: SExp, eligible: set[tuple[str, str]], *, all_text: bool = False):
    """Yield ``(node, side, kind, label, layer)`` for the eligible printed text of ``tree``.

    By default only the items outside the bounding-box text model are
    yielded: text boxes, tables and the fields other than Reference and
    Value. ``all_text`` adds ``gr_text``, ``fp_text`` and every field. A
    hidden ``fp_text`` or field is never yielded; ``gr_text``, text boxes
    and tables are always plotted by KiCad.
    """
    from kicad_tools.schema.pcb import FootprintText, GraphicText
    from kicad_tools.validate.rules.silkscreen import _silk_side

    def candidates():
        for node in tree.children:
            if node.name in ("gr_text_box", "table"):
                yield node, None, "table" if node.name == "table" else "text box", node.name
            elif all_text and node.name == "gr_text":
                legend = GraphicText.from_sexp(node)
                yield node, None, "text", " ".join(legend.text.split())[:20] or "gr_text"
            elif node.name in ("footprint", "module"):
                for child in node.children:
                    if child.name == "fp_text_box":
                        yield child, node, "text box", child.name
                    elif child.name == "property" and (
                        all_text or child.get_string(0) not in REFERENCE_FIELDS
                    ):
                        name = child.get_string(0) or "field"
                        yield (
                            child,
                            node,
                            "text",
                            name.lower() if name in REFERENCE_FIELDS else name,
                        )
                    elif all_text and child.name == "fp_text":
                        yield (
                            child,
                            node,
                            "text",
                            FootprintText.from_sexp(child).text_type or "user",
                        )

    for node, parent, kind, label in candidates():
        if _is_hidden(node):
            continue
        layer_node = node.find_child("layer")
        layer = layer_node.get_string(0) if layer_node is not None else ""
        side = _silk_side(layer or "")
        if (side, kind) not in eligible:
            continue
        if parent is not None:
            owner = pcb._get_footprint_reference(parent) or parent.get_string(0) or "footprint"
            label = f"{owner} ({label})"
        yield node, side, kind, label, layer


def text_keepout_shapes(
    pcb: PCB,
    eligible: set[tuple[str, str]],
    board_path: Path | None,
    *,
    all_text: bool = False,
):
    """Yield (side, type, label, layer, shape, location, failure) for eligible text.

    ``shape`` and ``location`` are board-relative. A ``failure`` marks an
    item KiCad could not measure. Without ``board_path`` the text is measured
    without its project, so text variables stay unresolved.
    """
    from uuid import NAMESPACE_URL, uuid5

    from shapely.affinity import translate  # type: ignore[import-untyped]

    from kicad_tools.sexp.parser import SExp, parse_string, serialize_sexp

    tree = getattr(pcb, "_sexp", None)
    if tree is None or not eligible:
        return
    if not list(_source_items(pcb, tree, eligible, all_text=all_text)):
        return

    def cells(node):
        container = node.find_child("cells") if node.name == "table" else None
        if container is not None:
            for cell in container.find_children("table_cell"):
                span = cell.find_child("span")
                if span is None or all((span.get_int(i) or 0) > 0 for i in (0, 1)):
                    yield cell

    # KiCad rewrites a malformed, repeated or upper-case UUID when it loads a
    # board, and old boards omit them. Key the scratch copy by reproducible
    # synthetic identities; never publish invented identities or mutate the
    # caller's tree.
    tree = parse_string(serialize_sexp(tree))
    items = list(_source_items(pcb, tree, eligible, all_text=all_text))

    def lookup_id(node, scope):
        uid = str(uuid5(NAMESPACE_URL, f"kicad-tools/silk-keepout/{scope}/{node.name}"))
        identity = node.find_child("uuid")
        if identity is None:
            node.append(SExp.list("uuid", uid))
        else:
            identity.set_atom(0, uid)
        return uid

    requests = []
    labels = []
    for index, (node, _side, _kind, label, _layer) in enumerate(items):
        identity = node.find_child("uuid")
        authored = identity.get_string(0) if identity is not None else None
        uid = lookup_id(node, index)
        cell_ids = tuple(lookup_id(cell, f"{index}/{i}") for i, cell in enumerate(cells(node)))
        requests.append((uid, cell_ids))
        labels.append(f"{label} {{{authored}}}" if authored else label)
    project_path = board_path.with_suffix(".kicad_pro") if board_path is not None else None
    ox, oy = pcb._board_origin
    try:
        results = _native_shapes(
            serialize_sexp(tree),
            board_path.name if board_path is not None else "board.kicad_pcb",
            project_path.read_bytes() if project_path and project_path.is_file() else None,
            tuple(requests),
        )
        error = ""
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        results, error = {}, str(exc)
    for (_node, side, kind, _label, layer), (uid, _cells), label in zip(
        items, requests, labels, strict=True
    ):
        if uid not in results:
            yield (
                side,
                kind,
                label,
                layer,
                None,
                None,
                error or "KiCad could not identify this item",
            )
            continue
        geometry, (x, y) = results[uid]
        yield side, kind, label, layer, translate(geometry, -ox, -oy), (x - ox, y - oy), ""


def printed_text_shapes(pcb: PCB, sides: Iterable[str], board_path: Path | None):
    """Yield (side, label, layer, shape, location, failure) for the visible text on ``sides``.

    Covers every printed text item a fabricator's gerber shows: ``gr_text``,
    footprint fields and ``fp_text``, text boxes and table cells. The
    bounding-box text model never stands in for the glyphs.
    """
    eligible = {(side, kind) for side in sides for kind in TEXT_KINDS}
    for side, _kind, label, layer, shape, location, failure in text_keepout_shapes(
        pcb, eligible, board_path, all_text=True
    ):
        yield side, label, layer, shape, location, failure


@lru_cache(maxsize=4)
def _native_shapes(
    board: str,
    filename: str,
    project: bytes | None,
    requests: tuple[tuple[str, tuple[str, ...]], ...],
):
    """Measure one immutable board snapshot; check and repair can share identical snapshots."""
    from shapely.geometry import Polygon  # type: ignore[import-untyped]
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    from kicad_tools.validate.mask_copper_geometry import _resolve_native_python_command

    with tempfile.TemporaryDirectory(prefix="kct-silk-text-") as tmp:
        stage = Path(tmp)
        command, _ = _resolve_native_python_command(None, stage)
        if command is None:
            raise RuntimeError(
                "KiCad Python is unavailable. Install KiCad or set KCT_KICAD_DOCKER=1."
            )
        source = stage / filename
        source.write_text(board)
        if project is not None:
            source.with_suffix(".kicad_pro").write_bytes(project)
        request = stage / "request.json"
        output = stage / "shapes.json"
        request.write_text(json.dumps(dict(requests)))
        worker = Path(shutil.copy(__file__, stage))
        result = subprocess.run(
            [*command, str(worker), str(source), str(request), str(output)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode or not output.is_file():
            detail = result.stderr.strip().splitlines()
            raise RuntimeError(detail[-1] if detail else f"KiCad worker exited {result.returncode}")
        raw = json.loads(output.read_text())
        return {
            uid: (
                unary_union([Polygon(shell, holes).buffer(0) for shell, holes in outlines]),
                position,
            )
            for uid, (outlines, position) in raw.items()
        }


def _worker(board_path: Path, request_path: Path, output_path: Path) -> None:
    import pcbnew  # type: ignore[import-not-found]  # Provided by the selected KiCad runtime.

    board = pcbnew.LoadBoard(str(board_path))
    if board is None:
        raise ValueError("KiCad could not load the board")
    project = board_path.with_suffix(".kicad_pro")
    if project.is_file():
        manager = pcbnew.GetSettingsManager()
        if not manager.LoadProject(str(project)):
            raise ValueError("KiCad could not load the project for silk text measurement")
        board.SetProject(manager.GetProject(str(project)))
    requests = json.loads(request_path.read_text())
    objects = list(board.GetDrawings())
    for footprint in board.GetFootprints():
        objects.extend(footprint.GraphicalItems())
        objects.extend(footprint.GetFields())
    shapes: dict[str, Any] = {}

    def points(chain):
        return [
            (chain.CPoint(i).x / 1e6, chain.CPoint(i).y / 1e6) for i in range(chain.PointCount())
        ]

    for item in objects:
        uid = item.m_Uuid.AsString()
        if uid not in requests:
            continue
        if uid in shapes:
            raise ValueError(f"Ambiguous silk text UUID {uid}")
        polygons = [pcbnew.SHAPE_POLY_SET()]
        if isinstance(item, pcbnew.PCB_TEXTBOX) and not item.IsBorderEnabled():
            # KiCad's effective shape includes the frame even when it doesn't plot.
            item.TransformTextToPolySet(polygons[0], 0, 100, pcbnew.ERROR_INSIDE)
        else:
            item.GetEffectiveShape(item.GetLayer()).TransformToPolygon(
                polygons[0], 100, pcbnew.ERROR_INSIDE
            )
        for cell_uid in requests[uid]:
            # KiCad 10 exposes the cell's text-box API through BOARD_ITEM. Resolve
            # it on its own board so merged-cell placement and text variables survive.
            cell = pcbnew.Cast_to_PCB_TEXTBOX(board.ResolveItem(pcbnew.KIID(cell_uid), True))
            if cell is None:
                raise ValueError(f"KiCad could not resolve table cell {cell_uid}")
            glyphs = pcbnew.SHAPE_POLY_SET()
            cell.TransformTextToPolySet(glyphs, 0, 100, pcbnew.ERROR_INSIDE)
            polygons.append(glyphs)
        outlines = [
            (
                points(polygon.COutline(i)),
                [points(polygon.CHole(i, j)) for j in range(polygon.HoleCount(i))],
            )
            for polygon in polygons
            for i in range(polygon.OutlineCount())
        ]
        pos = item.GetPosition()
        shapes[uid] = (outlines, (pos.x / 1e6, pos.y / 1e6))
    output_path.write_text(json.dumps(shapes))


if __name__ == "__main__":
    _worker(*(Path(arg) for arg in sys.argv[1:]))
