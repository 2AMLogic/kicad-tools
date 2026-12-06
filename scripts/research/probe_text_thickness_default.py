#!/usr/bin/env python3
"""Black-box probe (Issue #11618): what stroke does KiCad plot for a text whose
file carries no ``(thickness ...)`` token?

Everything here is measured on the pinned KiCad image; nothing is inferred and
no KiCad source is read (clean-room rule, ``docs/clean-room.md``).  Other
releases are out of this script's reach: probed the same way for the #11618
PR, KiCad 7.0.11, 8.0.9 and 9.0.9 plot a token-less *footprint* text at
0.15 mm rather than at the size-derived value measured here.

One synthetic board carries a row of silkscreen texts, each with a unique
string: board-level ``gr_text``, footprint ``fp_text user`` and the reference /
value texts of both spellings (``fp_text reference|value`` and the KiCad 8+
``property`` node), with the thickness token absent, ``0`` or explicit, at
several sizes, non-square sizes and bold.

Part A -- SVG plot.  ``kicad-cli pcb export svg`` writes each text's glyph
strokes inside a group whose ``stroke-width`` is the pen width in mm.  A
``gr_line`` of known width and length proves that scale.  The width is read
per text, so nothing depends on rasterising the plot.

Part B -- Gerber plot.  ``kicad-cli pcb export gerbers`` on the same board:
every text stroke the fab receives is drawn with a circular aperture, so each
width measured in Part A must appear as an aperture diameter here.

Part C -- resave.  ``kicad-cli pcb upgrade --force`` loads the board and
writes it back, showing how KiCad itself serialises a token-less font and an
explicit ``(thickness 0)``.

The model checked against every row: a positive explicit thickness is plotted
as authored; otherwise the pen is ``height / 8``, or ``height / 5`` when the
font is bold.  The exit status is 0 only while the pinned image agrees.

Run from a checkout::

    KCT_KICAD_DOCKER=1 uv run python scripts/research/probe_text_thickness_default.py
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kicad_tools.cli.kicad_toolchain import (
    KICAD_DOCKER_ENV,
    PINNED_KICAD_VERSION,
    docker_fallback_enabled,
    evidence_toolchain,
)

#: The KiCad 10 board format every committed KiCad-10 board declares.
BOARD_VERSION = "20260206"

#: Divisor of the text height that gives KiCad's plotted default stroke.
REGULAR_DIVISOR = 8.0
#: The same for a bold font.
BOLD_DIVISOR = 5.0

#: ``(stroke width, y)`` of the ``gr_line`` scale references; each runs from
#: ``REFERENCE_X0`` to ``REFERENCE_X1`` on the board.
REFERENCE_LINES = ((0.05, 4.0), (0.15, 6.0), (0.2, 8.0))
REFERENCE_X0 = 4.0
REFERENCE_X1 = 60.0
#: The narrowest reference line is the only 0.05 mm stroke on the board, so
#: its path is the one that proves the SVG scale.
SCALE_REFERENCE_WIDTH = REFERENCE_LINES[0][0]

_TEXT_X = 5.0
_TEXT_PITCH = 5.0
_GR_TEXT_Y = 20.0
_FOOTPRINT_Y = 40.0


@dataclass(frozen=True)
class Probe:
    """One text on F.SilkS whose plotted stroke is measured."""

    label: str
    text: str
    size: tuple[float, float]
    thickness: float | None
    bold: bool = False
    kind: str = "gr_text"

    @property
    def height(self) -> float:
        return self.size[1]

    @property
    def expected(self) -> float:
        if self.thickness:
            return self.thickness
        return self.height / (BOLD_DIVISOR if self.bold else REGULAR_DIVISOR)

    @property
    def font(self) -> str:
        tokens = f"(size {self.size[0]:g} {self.size[1]:g})"
        if self.thickness is not None:
            tokens += f" (thickness {self.thickness:g})"
        if self.bold:
            tokens += " (bold yes)"
        return tokens


PROBES: tuple[Probe, ...] = (
    Probe("gr_text, no token, 2x1 mm", "G1", (2.0, 1.0), None),
    Probe("gr_text, (thickness 0), 2x1 mm", "G2", (2.0, 1.0), 0.0),
    Probe("gr_text, (thickness 0.15), 2x1 mm", "G3", (2.0, 1.0), 0.15),
    Probe("gr_text, no token, 1x0.5 mm", "G4", (1.0, 0.5), None),
    Probe("gr_text, no token, 4x2 mm", "G5", (4.0, 2.0), None),
    Probe("gr_text, no token, 8x4 mm", "G6", (8.0, 4.0), None),
    Probe("gr_text, no token, 1x1 mm", "G7", (1.0, 1.0), None),
    Probe("gr_text, no token, 1x2 mm", "G8", (1.0, 2.0), None),
    Probe("gr_text, no token, 1x1 mm, bold", "G9", (1.0, 1.0), None, bold=True),
    Probe("gr_text, no token, 2x2 mm, bold", "GA", (2.0, 2.0), None, bold=True),
    Probe("gr_text, (thickness 0.15), 1x1 mm, bold", "GB", (1.0, 1.0), 0.15, bold=True),
    Probe("fp_text user, no token, 1x1 mm", "U1", (1.0, 1.0), None, kind="user"),
    Probe("fp_text user, (thickness 0), 1x1 mm", "U2", (1.0, 1.0), 0.0, kind="user"),
    Probe("fp_text user, (thickness 0.15), 1x1 mm", "U3", (1.0, 1.0), 0.15, kind="user"),
    Probe("fp_text user, no token, 2x2 mm", "U4", (2.0, 2.0), None, kind="user"),
    Probe("fp_text reference, no token, 1x1 mm", "R1", (1.0, 1.0), None, kind="reference"),
    Probe("fp_text value, no token, 1x1 mm", "V1", (1.0, 1.0), None, kind="value"),
    Probe('property "Reference", no token, 1x1 mm', "R2", (1.0, 1.0), None, kind="property-ref"),
    Probe('property "Value", no token, 1x1 mm', "V2", (1.0, 1.0), None, kind="property-val"),
    Probe(
        'property "Reference", (thickness 0), 1x1 mm', "R3", (1.0, 1.0), 0.0, kind="property-ref"
    ),
)

_BOARD = """\
(kicad_pcb
    (version {version})
    (generator "pcbnew")
    (generator_version "10.0")
    (general (thickness 1.6))
    (paper "A4")
    (layers
        (0 "F.Cu" signal)
        (31 "B.Cu" signal)
        (36 "B.SilkS" user "B.Silkscreen")
        (37 "F.SilkS" user "F.Silkscreen")
        (44 "Edge.Cuts" user)
    )
    (setup (pad_to_mask_clearance 0))
    (net 0 "")
{lines}
{footprints}
    (gr_rect (start 2 2) (end {outline_end_x:g} 60)
        (stroke (width 0.1) (type solid))
        (fill no)
        (layer "Edge.Cuts"))
)
"""

_TEXT_NODE = """\
        ({head} (at {at}) (layer "F.SilkS")
            (uuid "{uuid}")
            (effects
                (font {font})
                (justify left bottom)
            )
        )
"""

#: How each reference / value spelling is written in the board file.
_FIELD_HEADS = {
    "reference": 'fp_text reference "{text}"',
    "value": 'fp_text value "{text}"',
    "property-ref": 'property "Reference" "{text}"',
    "property-val": 'property "Value" "{text}"',
}

#: Footprint library id of each reference / value spelling.
_FIELD_NAMES = {
    "reference": "ReferenceFpText",
    "value": "ValueFpText",
    "property-ref": "ReferenceProperty",
    "property-val": "ValueProperty",
}


def _uuid(index: int) -> str:
    return f"88888888-0000-4000-8000-{index:012d}"


def board_text() -> str:
    lines: list[str] = []
    for width, y in REFERENCE_LINES:
        lines.append(
            f"    (gr_line (start {REFERENCE_X0:g} {y:g}) (end {REFERENCE_X1:g} {y:g})"
            f' (stroke (width {width:g}) (type solid)) (layer "F.SilkS"))'
        )
    index = 0
    for probe in PROBES:
        if probe.kind != "gr_text":
            continue
        index += 1
        x = _TEXT_X + _TEXT_PITCH * (index - 1)
        lines.append(
            _TEXT_NODE.format(
                head=f'gr_text "{probe.text}"',
                at=f"{x:g} {_GR_TEXT_Y:g}",
                uuid=_uuid(index),
                font=probe.font,
            ).rstrip()
        )

    # Every ``fp_text user`` probe shares one footprint.
    users = [probe for probe in PROBES if probe.kind == "user"]
    body = "\n".join(
        _TEXT_NODE.format(
            head=f'fp_text user "{probe.text}"',
            at=f"0 {3 * (i + 1):g}",
            uuid=_uuid(100 + i),
            font=probe.font,
        ).rstrip()
        for i, probe in enumerate(users)
    )
    footprints = [_footprint("User", _TEXT_X, body, 1)]

    # A footprint keeps one reference and one value text, so each of those
    # probes gets a footprint of its own.
    columns = len(users)
    for index, probe in enumerate(p for p in PROBES if p.kind in _FIELD_HEADS):
        columns += 1
        x = _TEXT_X + _TEXT_PITCH * (columns - 1)
        body = _TEXT_NODE.format(
            head=_FIELD_HEADS[probe.kind].format(text=probe.text),
            at="0 0",
            uuid=_uuid(200 + index),
            font=probe.font,
        ).rstrip()
        footprints.append(_footprint(_FIELD_NAMES[probe.kind], x, body, 10 + index))

    return _BOARD.format(
        version=BOARD_VERSION,
        lines="\n".join(lines),
        footprints="\n".join(footprints),
        outline_end_x=_TEXT_X + _TEXT_PITCH * (columns + 1),
    )


def _footprint(name: str, x: float, body: str, index: int) -> str:
    return (
        f'    (footprint "Probe:{name}" (layer "F.Cu") (uuid "{_uuid(300 + index)}")'
        f" (at {x:g} {_FOOTPRINT_Y:g})\n"
        f"{body}\n"
        "        (attr smd)\n"
        '        (pad "1" smd circle (at 0 16) (size 1 1) (layers "F.Cu" "F.Mask")'
        f' (uuid "{_uuid(400 + index)}"))\n'
        "    )"
    )


# --- Part A: SVG plot --------------------------------------------------------


def svg_text_widths(svg: str) -> dict[str, float]:
    """``{plotted string: stroke width in mm}`` for every stroked text.

    KiCad's SVG plot emits each text as an invisible ``<text x y>`` marker, a
    ``<g class="stroked-text"><desc>`` naming the string, then the glyph
    paths, all inside the ``<g style="... stroke-width: ...">`` group that
    holds the pen width in force.
    """
    widths: dict[str, float] = {}
    width: float | None = None
    expect_desc = False
    in_desc = False
    position = 0
    for tag_match in re.finditer(r"<[^>]+>", svg):
        content = svg[position : tag_match.start()].strip()
        position = tag_match.end()
        tag = tag_match.group(0)
        if tag.startswith("<g"):
            if "class=" not in tag:
                match = re.search(r"stroke-width:([\d.]+)", tag)
                if match:
                    width = float(match.group(1))
                expect_desc = False
        elif tag.startswith("<text"):
            expect_desc = True
        elif tag == "<desc>" and expect_desc:
            in_desc = True
            expect_desc = False
        elif in_desc:
            if content and width is not None:
                widths[content] = width
            in_desc = False
    return widths


def svg_scale_reference(svg: str) -> float | None:
    """Length in SVG user units of the ``SCALE_REFERENCE_WIDTH`` line, if plotted."""
    match = re.search(
        rf'stroke-width:{SCALE_REFERENCE_WIDTH:.4f};.*?<path d="M([\d.]+) ([\d.]+)\s+L([\d.]+)',
        svg,
        re.S,
    )
    return abs(float(match.group(3)) - float(match.group(1))) if match else None


def plot_svg(board: Path, out: Path) -> tuple[dict[str, float], float | None]:
    """``({string: stroke width}, scale reference length)`` from one SVG plot."""
    out.mkdir(parents=True, exist_ok=True)
    svg_path = out / "probe.svg"
    _kicad_cli(
        "pcb",
        "export",
        "svg",
        "--layers",
        "F.SilkS",
        "--page-size-mode",
        "2",
        "--exclude-drawing-sheet",
        "--black-and-white",
        "--mode-single",
        "--output",
        str(svg_path),
        str(board),
    )
    svg = svg_path.read_text()
    return svg_text_widths(svg), svg_scale_reference(svg)


# --- Part B: Gerber plot -----------------------------------------------------


@dataclass(frozen=True)
class Aperture:
    code: int
    shape: str
    diameter: float
    draws: int = 0


def gerber_apertures(text: str) -> list[Aperture]:
    """Every aperture an X2 Gerber defines, with the number of draws using it."""
    apertures: dict[int, Aperture] = {}
    current: Aperture | None = None
    for raw in text.splitlines():
        line = raw.strip()
        match = re.match(r"%ADD(\d+)([A-Za-z_]),([^*]+)\*%$", line)
        if match:
            code = int(match.group(1))
            apertures[code] = Aperture(code, match.group(2), float(match.group(3)))
            continue
        if line.startswith("%T") or line.startswith("%L"):
            current = None
            continue
        match = re.match(r"^D(\d+)\*$", line)
        if match:
            current = apertures.get(int(match.group(1)))
        elif current is not None and "D01" in line:
            current = Aperture(current.code, current.shape, current.diameter, current.draws + 1)
            apertures[current.code] = current
    return sorted(apertures.values(), key=lambda aperture: aperture.diameter)


def plot_gerber(board: Path, out: Path) -> list[Aperture]:
    out.mkdir(parents=True, exist_ok=True)
    _kicad_cli(
        "pcb",
        "export",
        "gerbers",
        "--layers",
        "F.SilkS",
        "--output",
        str(out),
        str(board),
    )
    gerbers = [p for p in sorted(out.iterdir()) if p.suffix != ".gbrjob"]
    assert len(gerbers) == 1, f"unexpected plot output in {out}: {gerbers}"
    return gerber_apertures(gerbers[0].read_text())


# --- Part C: resave ----------------------------------------------------------


def _balanced(text: str, start: int) -> str:
    """The parenthesised node of *text* that begins at *start*."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return " ".join(text[start : index + 1].split()).replace(" )", ")")
    raise ValueError("unbalanced node")


def resaved_fonts(board: Path) -> dict[str, str]:
    """``{text: font node}`` as KiCad writes it back through ``pcb upgrade``."""
    copy = board.with_name("resaved.kicad_pcb")
    shutil.copyfile(board, copy)
    _kicad_cli("pcb", "upgrade", "--force", str(copy))
    text = copy.read_text()
    fonts: dict[str, str] = {}
    for probe in PROBES:
        quoted = f'"{probe.text}"'
        match = re.search(
            r'\((?:gr_text|fp_text(?: \w+)?|property "[A-Za-z]+") ' + re.escape(quoted),
            text,
        )
        if match is None:
            fonts[probe.text] = "<not found>"
            continue
        fonts[probe.text] = _balanced(text, text.index("(font", match.end()))
    return fonts


# --- harness -----------------------------------------------------------------


def _kicad_cli(*argv: str) -> str:
    proc = subprocess.run(["kicad-cli", *argv], capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        sys.exit(f"kicad-cli {' '.join(argv[:3])} failed:\n{(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


@contextmanager
def pinned_cli() -> Iterator[Any]:
    if not docker_fallback_enabled():
        sys.exit(f"set {KICAD_DOCKER_ENV}=1: the probe must run on the pinned image")
    with evidence_toolchain() as chain:
        print(f"kicad-cli {chain.version} ({chain.docker_image or chain.kicad_cli})")
        if chain.version != PINNED_KICAD_VERSION:
            sys.exit(f"not the pinned KiCad {PINNED_KICAD_VERSION}")
        yield chain


def _carries(apertures: list[Aperture], diameter: float) -> bool:
    return any(a.shape == "C" and a.draws and abs(a.diameter - diameter) < 1e-6 for a in apertures)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="kct-11618-") as tmp, pinned_cli():
        root = Path(tmp)
        board = root / "text_thickness_probe.kicad_pcb"
        board.write_text(board_text())
        widths, reference_length = plot_svg(board, root / "svg")
        apertures = plot_gerber(board, root / "gerber")
        fonts = resaved_fonts(board)

    expected_length = REFERENCE_X1 - REFERENCE_X0
    scale_ok = reference_length is not None and abs(reference_length - expected_length) < 1e-3
    print(
        f"\n== A: plotted stroke width (mm), kicad-cli {PINNED_KICAD_VERSION} SVG plot ==\n"
        f"  scale: the {SCALE_REFERENCE_WIDTH:g} mm reference line is {expected_length:g} mm "
        f"long on the board and {reference_length} SVG units long in the plot"
    )
    failures = 0
    for probe in PROBES:
        plotted = widths.get(probe.text)
        agrees = scale_ok and plotted is not None and abs(plotted - probe.expected) < 1e-4
        failures += not agrees
        print(
            f"  {'OK' if agrees else '??'} {probe.label:<46} -> "
            f"{'NOT PLOTTED' if plotted is None else f'{plotted:.4f}'} "
            f"(model {probe.expected:.4f}); resaved font: {fonts[probe.text]}"
        )

    print("\n== B: Gerber apertures (what the fab receives), draws per aperture ==")
    for aperture in apertures:
        print(
            f"  D{aperture.code} {aperture.shape},{aperture.diameter:.6f}  draws={aperture.draws}"
        )

    for probe in PROBES:
        plotted = widths.get(probe.text)
        if plotted is None or not _carries(apertures, plotted):
            failures += 1
            print(f"no Gerber aperture draws the plotted stroke of: {probe.label}")
    for width, _y in REFERENCE_LINES:
        if not _carries(apertures, width):
            failures += 1
            print(f"scale reference line of width {width:g} mm has no Gerber aperture")

    print(
        f"\n{len(PROBES) - failures}/{len(PROBES)} texts agree with the model: "
        f"explicit thickness as authored, otherwise height / {REGULAR_DIVISOR:g} "
        f"(bold: height / {BOLD_DIVISOR:g})"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
