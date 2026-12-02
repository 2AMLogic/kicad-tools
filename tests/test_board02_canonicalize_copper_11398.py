"""Regression tests for Board 02's ``_canonicalize_copper`` persistence (Issue #11398).

``boards/02-charlieplex-led/generate_design.py::_canonicalize_copper`` previously
sorted ``pcb.segments`` and assigned ``seg.uuid`` on the detached dataclass list,
then called ``pcb.save()`` which serialized the unmodified ``_sexp`` tree. Neither
the segment order nor the canonical UUIDs ever reached disk.
"""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import sys
import uuid as uuidlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_tools.sexp import SExp, parse_file

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD_DIR = REPO_ROOT / "boards" / "02-charlieplex-led"
BOARD02_ROUTED_PCB = BOARD_DIR / "output" / "charlieplex_3x3_routed.kicad_pcb"

PCB_TEMPLATE = """(kicad_pcb
\t(version 20240108)
\t(generator "pcbnew")
\t(generator_version "8.0")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(31 "B.Cu" signal)
\t)
\t(net 0 "")
\t(net 1 "A")
\t(net 2 "B")
{items}
)
"""


def _load_recipe(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(BOARD_DIR))
    monkeypatch.delitem(sys.modules, "design_spec", raising=False)
    spec = importlib.util.spec_from_file_location(
        "board02_generate_design_11398", BOARD_DIR / "generate_design.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seg_sexp(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    width: float = 0.2,
    layer: str = "F.Cu",
    net: int = 1,
    uid: str | None = None,
    locked: bool = False,
) -> str:
    parts = [
        "\t(segment",
        f"\t\t(start {start[0]} {start[1]})",
        f"\t\t(end {end[0]} {end[1]})",
        f"\t\t(width {width})",
        f'\t\t(layer "{layer}")',
        f"\t\t(net {net})",
    ]
    if locked:
        parts.append("\t\t(locked yes)")
    if uid is not None:
        parts.append(f'\t\t(uuid "{uid}")')
    parts.append("\t)")
    return "\n".join(parts)


def _node_key(node: SExp) -> tuple[str, int, float, float, float, float, float]:
    layer_node = node.find_child("layer")
    layer = (layer_node.get_string(0) if layer_node is not None else None) or ""
    net_node = node.find_child("net")
    net_number = (net_node.get_int(0) if net_node is not None else None) or 0
    start_node = node.find_child("start")
    start_x = (start_node.get_float(0) if start_node is not None else None) or 0.0
    start_y = (start_node.get_float(1) if start_node is not None else None) or 0.0
    end_node = node.find_child("end")
    end_x = (end_node.get_float(0) if end_node is not None else None) or 0.0
    end_y = (end_node.get_float(1) if end_node is not None else None) or 0.0
    width_node = node.find_child("width")
    width = (width_node.get_float(0) if width_node is not None else None) or 0.0
    return (
        layer,
        net_number,
        round(start_x, 6),
        round(start_y, 6),
        round(end_x, 6),
        round(end_y, 6),
        width,
    )


def _expected_uuid(index: int, seg_key: tuple[str, int, float, float, float, float, float]) -> str:
    return str(uuidlib.uuid5(uuidlib.NAMESPACE_OID, f"board02-copper:{index}:{seg_key}"))


def _read_segments(path: Path) -> list[SExp]:
    doc = parse_file(path)
    return [child for child in doc.children if child.name == "segment"]


def test_canonicalize_copper_persists_order_and_uuids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out-of-order pruned/re-added segment with a stale uuid is sorted and restamped on disk."""
    recipe = _load_recipe(monkeypatch)
    via_uuid = "99999999-9999-4999-8999-999999999999"
    via = (
        "\t(via\n\t\t(at 15 15)\n\t\t(size 0.8)\n\t\t(drill 0.3)\n"
        f'\t\t(layers "F.Cu" "B.Cu")\n\t\t(net 1)\n\t\t(uuid "{via_uuid}")\n\t)'
    )
    items = [
        _seg_sexp(
            (20.0, 10.0), (30.0, 10.0), layer="F.Cu", net=2, uid="stale-0000-0000-0000-000000000001"
        ),
        _seg_sexp(
            (10.0, 20.0), (20.0, 20.0), layer="F.Cu", net=1, uid="stale-0000-0000-0000-000000000002"
        ),
        via,
        # Prune/re-add case: earliest geometry key appended last with a fresh stale uuid.
        _seg_sexp(
            (5.0, 5.0),
            (10.0, 5.0),
            layer="B.Cu",
            net=1,
            width=0.5,
            uid="stale-0000-0000-0000-000000000003",
        ),
    ]
    pcb_path = tmp_path / "board.kicad_pcb"
    pcb_path.write_text(PCB_TEMPLATE.format(items="\n".join(items)), encoding="utf-8")

    recipe._canonicalize_copper(pcb_path)

    segs = _read_segments(pcb_path)
    assert len(segs) == 3
    keys = [_node_key(s) for s in segs]
    assert keys == sorted(keys)
    assert keys[0] == ("B.Cu", 1, 5.0, 5.0, 10.0, 5.0, 0.5)
    for index, (seg_node, seg_key) in enumerate(zip(segs, keys, strict=True)):
        uuid_node = seg_node.find_child("uuid")
        assert uuid_node is not None
        assert uuid_node.get_string(0) == _expected_uuid(index, seg_key)

    # Non-segment children (e.g. vias) keep their own uuids untouched.
    doc = parse_file(pcb_path)
    vias = [child for child in doc.children if child.name == "via"]
    assert len(vias) == 1
    assert vias[0].find_child("uuid").get_string(0) == via_uuid


def test_canonicalize_copper_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second call leaves the file byte-identical."""
    recipe = _load_recipe(monkeypatch)
    items = [
        _seg_sexp((30.0, 10.0), (40.0, 10.0), layer="F.Cu", net=2, uid="stale-1"),
        _seg_sexp((10.0, 10.0), (20.0, 10.0), layer="B.Cu", net=1, uid="stale-2"),
    ]
    pcb_path = tmp_path / "idempotent.kicad_pcb"
    pcb_path.write_text(PCB_TEMPLATE.format(items="\n".join(items)), encoding="utf-8")

    recipe._canonicalize_copper(pcb_path)
    first_bytes = pcb_path.read_bytes()
    first_sha = hashlib.sha256(first_bytes).hexdigest()

    recipe._canonicalize_copper(pcb_path)
    second_bytes = pcb_path.read_bytes()
    assert hashlib.sha256(second_bytes).hexdigest() == first_sha
    assert second_bytes == first_bytes


def test_canonicalize_copper_zero_segments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A PCB with zero segments succeeds and stays byte-identical on repeat calls."""
    recipe = _load_recipe(monkeypatch)
    pcb_path = tmp_path / "empty.kicad_pcb"
    pcb_path.write_text(PCB_TEMPLATE.format(items=""), encoding="utf-8")

    recipe._canonicalize_copper(pcb_path)
    first_bytes = pcb_path.read_bytes()
    assert _read_segments(pcb_path) == []

    recipe._canonicalize_copper(pcb_path)
    assert pcb_path.read_bytes() == first_bytes


def test_canonicalize_copper_duplicate_keys_stable_and_distinct_uuids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two segments with identical keys keep stable relative order and get distinct uuids."""
    recipe = _load_recipe(monkeypatch)
    items = [
        _seg_sexp((10.0, 10.0), (20.0, 10.0), layer="F.Cu", net=1, uid="dup-a", locked=True),
        _seg_sexp((10.0, 10.0), (20.0, 10.0), layer="F.Cu", net=1, uid="dup-b", locked=False),
    ]
    pcb_path = tmp_path / "dups.kicad_pcb"
    pcb_path.write_text(PCB_TEMPLATE.format(items="\n".join(items)), encoding="utf-8")

    recipe._canonicalize_copper(pcb_path)
    first_bytes = pcb_path.read_bytes()
    segs = _read_segments(pcb_path)
    assert len(segs) == 2
    assert segs[0].find_child("locked") is not None
    assert segs[1].find_child("locked") is None

    k = _node_key(segs[0])
    assert _node_key(segs[1]) == k
    uuid0 = segs[0].find_child("uuid").get_string(0)
    uuid1 = segs[1].find_child("uuid").get_string(0)
    assert uuid0 == _expected_uuid(0, k)
    assert uuid1 == _expected_uuid(1, k)
    assert uuid0 != uuid1

    recipe._canonicalize_copper(pcb_path)
    assert pcb_path.read_bytes() == first_bytes


def test_canonicalize_copper_adds_missing_uuid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segment without an existing uuid child receives its canonical uuid."""
    recipe = _load_recipe(monkeypatch)
    items = [
        _seg_sexp((12.5, 8.0), (15.0, 8.0), layer="F.Cu", net=1, uid=None),
    ]
    pcb_path = tmp_path / "no_uuid.kicad_pcb"
    pcb_path.write_text(PCB_TEMPLATE.format(items="\n".join(items)), encoding="utf-8")

    recipe._canonicalize_copper(pcb_path)
    first_bytes = pcb_path.read_bytes()
    (seg_node,) = _read_segments(pcb_path)
    uuid_node = seg_node.find_child("uuid")
    assert uuid_node is not None
    assert uuid_node.get_string(0) == _expected_uuid(0, _node_key(seg_node))

    recipe._canonicalize_copper(pcb_path)
    assert pcb_path.read_bytes() == first_bytes


def test_release_cleanup_rechecks_the_refilled_optimizer_input(tmp_path, monkeypatch):
    from kicad_tools.cli import runner

    recipe = _load_recipe(monkeypatch)
    pcb = tmp_path / "refill.kicad_pcb"
    pcb.write_text(PCB_TEMPLATE.format(items='(title_block (rev "initial"))'))
    checked = []

    def optimize(path):
        text = path.read_text()
        if '"refill-exposed"' in text:
            path.write_text(text.replace('"refill-exposed"', '"settled"'))

    def refill(path):
        text = path.read_text()
        checked.append('"settled"' in text)
        path.write_text(text.replace('"initial"', '"refill-exposed"'))
        return SimpleNamespace(success=True)

    monkeypatch.setattr(recipe, "_optimize_release_traces", optimize)
    monkeypatch.setattr(runner, "run_refill_zones", refill)
    recipe.stabilize_release_copper(pcb)

    assert '"settled"' in pcb.read_text()
    assert checked[-2:] == [True, True]


def test_canonicalize_copper_on_board02_routed_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running on a scratch copy of Board 02 sorts all segments, sets canonical uuids, and is idempotent."""
    recipe = _load_recipe(monkeypatch)
    copy = tmp_path / BOARD02_ROUTED_PCB.name
    shutil.copy2(BOARD02_ROUTED_PCB, copy)

    recipe._canonicalize_copper(copy)
    first_bytes = copy.read_bytes()
    segs = _read_segments(copy)
    assert len(segs) == 161  # re-routed from the #11381 placement (was 142)
    keys = [_node_key(s) for s in segs]
    assert keys == sorted(keys)
    for index, (seg_node, seg_key) in enumerate(zip(segs, keys, strict=True)):
        uuid_node = seg_node.find_child("uuid")
        assert uuid_node is not None
        assert uuid_node.get_string(0) == _expected_uuid(index, seg_key)

    recipe._canonicalize_copper(copy)
    assert copy.read_bytes() == first_bytes
