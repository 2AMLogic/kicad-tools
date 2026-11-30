"""Generate the pinned-KiCad golden board for ``kct footprint promote`` (#10903).

Builds ``pcbnew_text_boxes_and_inner_flip.kicad_pcb`` through ``pcbnew`` so the
regression suite tests real KiCad serialization rather than hand-written
S-expressions:

* ``Acme:Widget`` ``U1..U4`` -- one edited footprint placed at four poses
  (front ``0°``, front ``30°``, back ``FLIP_DIRECTION_LEFT_RIGHT``, back
  ``FLIP_DIRECTION_LEFT_RIGHT`` + ``30°`` so the ``30°`` box aligns with the
  sheet axes and ``pcbnew`` writes ``start``/``end`` + ``(angle 150)``),
  carrying a ``knockout`` ``fp_text_box``, a ``30°`` rotated ``fp_text_box``, a
  ``90°`` text-angle ``fp_text_box``, a ``knockout`` ``fp_text``, ``In1.Cu``
  ``fp_text`` + ``fp_text_box`` on a 4-layer stackup, and ``Cmts.User``
  ``fp_text`` + ``fp_text_box``.
* ``Acme:Widget`` ``U5..U8`` -- four divergent singletons, each varying a
  single artwork-bearing setting from ``U1`` (``U5``: text-box ``knockout``
  off; ``U6``: text-box ``angle`` ``0°`` on the same rectangle as ``TA90``;
  ``U7``: ``ROT30`` unrotated; ``U8``: ``fp_text`` ``knockout`` off).
* ``Acme:InnerPair`` ``J1..J2`` -- front and ``FLIP_DIRECTION_TOP_BOTTOM``
  pair with ``In1.Cu`` copper text and an ordinary (``knockout no``) silkscreen
  text box.

Regenerate with the CI-pinned KiCad 10.0.6 image::

    docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/work" -w /work \\
        kicad/kicad@sha256:18693567392b80da435f9fa952ce3a3e534c66eb5a6033f5b9c80aa3b19dd3ec \\
        python3 tests/fixtures/footprint_promote/generate_golden.py
"""

from __future__ import annotations

from pathlib import Path

import pcbnew  # type: ignore[import-not-found]
from pcbnew import EDA_ANGLE, VECTOR2I  # type: ignore[import-not-found]

OUT_FILE = Path(__file__).resolve().parent / "pcbnew_text_boxes_and_inner_flip.kicad_pcb"


def _mm(value: float) -> int:
    return pcbnew.FromMM(value)


def _deg(value: float) -> EDA_ANGLE:
    return EDA_ANGLE(value, pcbnew.DEGREES_T)


def _add_pad(fp: object, number: str, dx: float, dy: float) -> None:
    ax, ay = fp.GetPosition().x, fp.GetPosition().y
    pad = pcbnew.PAD(fp)
    pad.SetNumber(number)
    pad.SetShape(pcbnew.PAD_SHAPE_ROUNDRECT)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    pad.SetSize(VECTOR2I(_mm(0.8), _mm(0.95)))
    pad.SetPosition(VECTOR2I(ax + _mm(dx), ay + _mm(dy)))
    lset = pcbnew.LSET()
    lset.AddLayer(pcbnew.F_Cu)
    lset.AddLayer(pcbnew.F_Paste)
    lset.AddLayer(pcbnew.F_Mask)
    pad.SetLayerSet(lset)
    fp.Add(pad)


def _add_text_box(
    fp: object,
    text: str,
    layer: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    knockout: bool = False,
    text_angle: float = 0.0,
    box_rotate: float = 0.0,
) -> None:
    ax, ay = fp.GetPosition().x, fp.GetPosition().y
    tb = pcbnew.PCB_TEXTBOX(fp)
    tb.SetLayer(layer)
    tb.SetText(text)
    tb.SetStart(VECTOR2I(ax + _mm(x0), ay + _mm(y0)))
    tb.SetEnd(VECTOR2I(ax + _mm(x1), ay + _mm(y1)))
    tb.SetIsKnockout(knockout)
    tb.SetBorderEnabled(True)
    if text_angle:
        tb.SetTextAngle(_deg(text_angle))
    if box_rotate:
        cx = ax + _mm((x0 + x1) / 2.0)
        cy = ay + _mm((y0 + y1) / 2.0)
        tb.Rotate(VECTOR2I(cx, cy), _deg(box_rotate))
    fp.Add(tb)


def _add_text(
    fp: object,
    text: str,
    layer: int,
    dx: float,
    dy: float,
    *,
    knockout: bool = False,
) -> None:
    ax, ay = fp.GetPosition().x, fp.GetPosition().y
    item = pcbnew.PCB_TEXT(fp)
    item.SetLayer(layer)
    item.SetText(text)
    item.SetPosition(VECTOR2I(ax + _mm(dx), ay + _mm(dy)))
    item.SetIsKnockout(knockout)
    fp.Add(item)


def _build_widget(
    board: object,
    ref: str,
    x: float,
    y: float,
    *,
    ko_box: bool = True,
    ta90_angle: float = 90.0,
    rot30_box: float = 30.0,
    ko_text: bool = True,
) -> object:
    fp = pcbnew.FOOTPRINT(board)
    fp.SetFPID(pcbnew.LIB_ID("Acme", "Widget"))
    fp.SetReference(ref)
    fp.SetValue("Widget")
    fp.SetPosition(VECTOR2I(_mm(x), _mm(y)))

    _add_pad(fp, "1", -0.8, 0.0)
    _add_pad(fp, "2", 0.8, 0.0)
    _add_text_box(fp, "KO", pcbnew.F_SilkS, -4.0, 4.0, 4.0, 9.0, knockout=ko_box)
    _add_text_box(fp, "ROT30", pcbnew.F_SilkS, -4.0, -10.0, 4.0, -5.0, box_rotate=rot30_box)
    if ta90_angle == 90.0:
        _add_text_box(fp, "TA90", pcbnew.F_SilkS, 6.0, -2.5, 14.0, 2.5, text_angle=90.0)
    else:
        # Same corner rectangle (6, -10.5)..(11, -2.5) that SetTextAngle(90) leaves,
        # differing solely in the angle token.
        _add_text_box(fp, "TA90", pcbnew.F_SilkS, 6.0, -10.5, 11.0, -2.5, text_angle=ta90_angle)
    _add_text(fp, "TXT_KO", pcbnew.F_SilkS, 0.0, 12.0, knockout=ko_text)
    _add_text(fp, "IN1_TXT", pcbnew.In1_Cu, 0.0, 15.0)
    _add_text_box(fp, "IN1_TB", pcbnew.In1_Cu, -3.0, 17.0, 3.0, 20.0)
    _add_text(fp, "CMTS_TXT", pcbnew.Cmts_User, 0.0, -13.0)
    _add_text_box(fp, "CMTS_TB", pcbnew.Cmts_User, -3.0, -18.0, 3.0, -15.0)
    return fp


def main() -> None:
    board = pcbnew.CreateEmptyBoard()
    board.SetCopperLayerCount(4)

    edge = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_RECT)
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetStart(VECTOR2I(_mm(0), _mm(0)))
    edge.SetEnd(VECTOR2I(_mm(360), _mm(160)))
    board.Add(edge)

    u1 = _build_widget(board, "U1", 40.0, 45.0)
    board.Add(u1)

    for ref, x, y, rot, flip_dir in [
        ("U2", 85.0, 45.0, 30.0, None),
        ("U3", 130.0, 45.0, 0.0, pcbnew.FLIP_DIRECTION_LEFT_RIGHT),
        ("U4", 175.0, 45.0, 30.0, pcbnew.FLIP_DIRECTION_LEFT_RIGHT),
    ]:
        clone = pcbnew.Cast_to_FOOTPRINT(u1.Duplicate(False))
        clone.SetReference(ref)
        clone.SetPosition(VECTOR2I(_mm(x), _mm(y)))
        if flip_dir is not None:
            clone.Flip(clone.GetPosition(), flip_dir)
        if rot:
            clone.Rotate(clone.GetPosition(), _deg(rot))
        board.Add(clone)

    board.Add(_build_widget(board, "U5", 220.0, 45.0, ko_box=False))
    board.Add(_build_widget(board, "U6", 265.0, 45.0, ta90_angle=0.0))
    board.Add(_build_widget(board, "U7", 310.0, 45.0, rot30_box=0.0))
    board.Add(_build_widget(board, "U8", 40.0, 115.0, ko_text=False))

    j1 = pcbnew.FOOTPRINT(board)
    j1.SetFPID(pcbnew.LIB_ID("Acme", "InnerPair"))
    j1.SetReference("J1")
    j1.SetValue("InnerPair")
    j1.SetPosition(VECTOR2I(_mm(110.0), _mm(115.0)))
    _add_pad(j1, "1", -0.8, 0.0)
    _add_pad(j1, "2", 0.8, 0.0)
    _add_text_box(j1, "ORD", pcbnew.F_SilkS, -4.0, -2.5, 4.0, 2.5, knockout=False)
    _add_text(j1, "INNER", pcbnew.In1_Cu, 0.0, 5.0)
    board.Add(j1)

    j2 = pcbnew.Cast_to_FOOTPRINT(j1.Duplicate(False))
    j2.SetReference("J2")
    j2.SetPosition(VECTOR2I(_mm(165.0), _mm(115.0)))
    j2.Flip(j2.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    board.Add(j2)

    pcbnew.SaveBoard(str(OUT_FILE), board, aSkipSettings=True)
    for ext in (".kicad_pro", ".kicad_prl"):
        OUT_FILE.with_suffix(ext).unlink(missing_ok=True)
    print(f"Wrote {OUT_FILE} (pcbnew {pcbnew.Version()})")


if __name__ == "__main__":
    main()
