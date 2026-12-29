#!/usr/bin/env python3
"""Seeded synthetic dense board for lattice routing (issue #11962).

About 300 footprints and 240 signal nets on a 4-layer board whose inner layers
are GND and +3V3 planes: LQFP-64 and QFN-32 parts at 0.5 mm pitch among 0402
resistors and capacitors.  Signals route on F.Cu / B.Cu only and the two plane
nets are skipped.  The output depends on ``--seed`` alone (standard-library
``random``), so the same seed always writes the same bytes.

Generate the board, then route it (the command issue #11962 reports)::

    uv run python scripts/research/gen_dense_lattice_board.py -o dense.kicad_pcb
    uv run kct route dense.kicad_pcb -o dense_routed.kicad_pcb \\
        --layers 4 --no-auto-layers --route-engine lattice --strategy basic \\
        --preserve-existing --strict-layers --skip-nets GND,+3V3 \\
        --trace-width 0.2 --clearance 0.15 --via-diameter 0.6 --via-drill 0.3 \\
        --no-auto-pour --no-silk-fix --timeout 800

Net topology (240 nets, 280 two-pad links once routed):

* 90 series resistors, each splitting one IC-to-IC signal into two nets;
* 60 direct IC-to-IC nets, 40 of them with a 0402 pull-up to +3V3;
* the remaining footprints are decoupling capacitors between +3V3 and GND.
"""

from __future__ import annotations

import argparse
import math
import random
from dataclasses import dataclass, field
from pathlib import Path

BOARD_W = 80.0
BOARD_H = 62.0
PITCH = 0.5

FOOTPRINT_TOTAL = 300
SERIES_CHAINS = 90
DIRECT_NETS = 60
PULL_UPS = 40
SIGNAL_NETS = 2 * SERIES_CHAINS + DIRECT_NETS

GND = "GND"
VCC = "+3V3"


@dataclass(frozen=True)
class Package:
    """A square quad package: pins counter-clockwise from the top of the left side."""

    name: str
    per_side: int
    pad_radius: float  # pad centre distance from the part centre
    pad_long: float
    pad_wide: float
    courtyard: float
    exposed_pad: float = 0.0


LQFP64 = Package("Package_QFP:LQFP-64_10x10mm_P0.5mm", 16, 5.675, 1.5, 0.28, 13.0)
QFN32 = Package("Package_DFN_QFN:QFN-32-1EP_5x5mm_P0.5mm", 8, 2.45, 0.8, 0.25, 5.9, 3.4)


@dataclass
class Part:
    ref: str
    footprint: str
    x: float
    y: float
    rotation: int = 0
    # (number, dx, dy, width, height, net name) in board-axis offsets
    pads: list[tuple[str, float, float, float, float, str]] = field(default_factory=list)


@dataclass
class Pin:
    """One signal-capable IC pin."""

    ic: int
    index: int  # position in Part.pads
    angle: float
    used: bool = False


class Occupancy:
    """Courtyard rectangles already placed."""

    def __init__(self) -> None:
        self.boxes: list[tuple[float, float, float, float]] = []

    def free(self, x: float, y: float, w: float, h: float) -> bool:
        if x - w / 2 < 0.8 or x + w / 2 > BOARD_W - 0.8:
            return False
        if y - h / 2 < 0.8 or y + h / 2 > BOARD_H - 0.8:
            return False
        return all(
            abs(x - bx) >= (w + bw) / 2 or abs(y - by) >= (h + bh) / 2
            for bx, by, bw, bh in self.boxes
        )

    def add(self, x: float, y: float, w: float, h: float) -> None:
        self.boxes.append((x, y, w, h))

    def place_near(self, x: float, y: float, w: float, h: float) -> tuple[float, float]:
        """The free spot nearest ``(x, y)`` on a 0.25 mm grid."""
        for ring in range(0, 400):
            radius = ring * 0.25
            steps = max(1, int(2 * math.pi * radius / 0.25))
            for k in range(steps):
                a = 2 * math.pi * k / steps
                cx = round((x + radius * math.cos(a)) * 4) / 4
                cy = round((y + radius * math.sin(a)) * 4) / 4
                if self.free(cx, cy, w, h):
                    self.add(cx, cy, w, h)
                    return cx, cy
        raise RuntimeError("no free spot for a passive: enlarge the board")


def _quad(ref: str, pkg: Package, x: float, y: float) -> Part:
    part = Part(ref, pkg.name, x, y)
    n = pkg.per_side
    span = (n - 1) * PITCH
    r = pkg.pad_radius
    number = 1
    for side in range(4):
        for k in range(n):
            t = -span / 2 + k * PITCH
            dx, dy = [(-r, t), (t, r), (r, -t), (-t, -r)][side]
            w, h = (pkg.pad_long, pkg.pad_wide) if side % 2 == 0 else (pkg.pad_wide, pkg.pad_long)
            part.pads.append((str(number), dx, dy, w, h, ""))
            number += 1
    if pkg.exposed_pad:
        part.pads.append((str(number), 0.0, 0.0, pkg.exposed_pad, pkg.exposed_pad, GND))
    return part


def _passive(ref: str, kind: str, x: float, y: float, rotation: int, nets: tuple[str, str]) -> Part:
    footprint = {"R": "Resistor_SMD:R_0402_1005Metric", "C": "Capacitor_SMD:C_0402_1005Metric"}[
        kind
    ]
    part = Part(ref, footprint, x, y, rotation)
    for number, sign, net in (("1", -1, nets[0]), ("2", 1, nets[1])):
        if rotation % 180 == 0:
            part.pads.append((number, sign * 0.51, 0.0, 0.54, 0.64, net))
        else:
            part.pads.append((number, 0.0, sign * 0.51, 0.64, 0.54, net))
    return part


def _set_net(part: Part, index: int, net: str) -> None:
    number, dx, dy, w, h, _old = part.pads[index]
    part.pads[index] = (number, dx, dy, w, h, net)


def build_board(seed: int = 11962) -> list[Part]:
    """The parts of the synthetic board for *seed*, nets assigned."""
    rng = random.Random(seed)
    occupancy = Occupancy()

    # -- ICs on a jittered 4 x 3 grid -------------------------------------
    cells = [(11.0 + 19.3 * c, 11.0 + 20.0 * r) for r in range(3) for c in range(4)]
    rng.shuffle(cells)
    packages = [LQFP64] * 4 + [QFN32] * 6
    ics: list[Part] = []
    for i, pkg in enumerate(packages):
        cx, cy = cells[i]
        x = round((cx + rng.uniform(-1.0, 1.0)) * 4) / 4
        y = round((cy + rng.uniform(-1.0, 1.0)) * 4) / 4
        ics.append(_quad(f"U{i + 1}", pkg, x, y))
        occupancy.add(x, y, pkg.courtyard, pkg.courtyard)

    # -- power pins every eighth position, the rest signal-capable ---------
    pins: list[list[Pin]] = []
    power_pins: list[tuple[int, int]] = []
    for i, ic in enumerate(ics):
        mine: list[Pin] = []
        for index, (_n, dx, dy, _w, _h, net) in enumerate(ic.pads):
            if net:
                continue
            if index % 8 == 3:
                _set_net(ic, index, VCC if (index // 8) % 2 else GND)
                power_pins.append((i, index))
                continue
            mine.append(Pin(i, index, math.atan2(dy, dx)))
        pins.append(mine)

    # -- which ICs talk to which (nearer parts more often) -----------------
    def pick_pair() -> tuple[int, int]:
        while True:
            a = rng.choices(range(len(ics)), weights=[len(p) for p in pins])[0]
            others = [b for b in range(len(ics)) if b != a]
            weights = [
                len(pins[b]) / math.hypot(ics[a].x - ics[b].x, ics[a].y - ics[b].y) ** 3
                for b in others
            ]
            b = rng.choices(others, weights=weights)[0]
            if demand[a] < len(pins[a]) and demand[b] < len(pins[b]):
                return a, b

    demand = [0] * len(ics)
    links: list[tuple[int, int]] = []
    for _ in range(SERIES_CHAINS + DIRECT_NETS):
        a, b = pick_pair()
        demand[a] += 1
        demand[b] += 1
        links.append((a, b))

    # -- pins in the angular order of their partners (few forced crossings) --
    ends: list[list[tuple[float, int, int]]] = [[] for _ in ics]
    for link, (a, b) in enumerate(links):
        for end, (here, there) in enumerate(((a, b), (b, a))):
            bearing = math.atan2(ics[there].y - ics[here].y, ics[there].x - ics[here].x)
            ends[here].append((bearing + rng.gauss(0.0, 0.25), link, end))
    pin_of: dict[tuple[int, int], Pin] = {}
    for i, wanted in enumerate(ends):
        free = list(pins[i])
        for bearing, link, end in sorted(wanted):
            best = min(
                free,
                key=lambda p: abs(math.remainder(p.angle - bearing, 2 * math.pi)),
            )
            free.remove(best)
            best.used = True
            pin_of[(link, end)] = best

    def pin_xy(pin: Pin) -> tuple[float, float]:
        ic = ics[pin.ic]
        return ic.x + ic.pads[pin.index][1], ic.y + ic.pads[pin.index][2]

    # -- series resistors and direct nets ----------------------------------
    parts: list[Part] = list(ics)
    resistors = 0
    net_number = 0

    def new_net() -> str:
        nonlocal net_number
        net_number += 1
        return f"SIG{net_number:03d}"

    def resistor_near(pin: Pin, nets: tuple[str, str]) -> None:
        nonlocal resistors
        resistors += 1
        px, py = pin_xy(pin)
        ic = ics[pin.ic]
        ux, uy = math.cos(pin.angle), math.sin(pin.angle)
        reach = rng.uniform(2.0, 3.5)
        rotation = 0 if abs(px - ic.x) > abs(py - ic.y) else 90
        w, h = (2.1, 1.2) if rotation == 0 else (1.2, 2.1)
        x, y = occupancy.place_near(px + reach * ux, py + reach * uy, w, h)
        parts.append(_passive(f"R{resistors}", "R", x, y, rotation, nets))

    for link in range(len(links)):
        head, tail = pin_of[(link, 0)], pin_of[(link, 1)]
        if link < SERIES_CHAINS:
            first, second = new_net(), new_net()
            _set_net(ics[head.ic], head.index, first)
            _set_net(ics[tail.ic], tail.index, second)
            resistor_near(head, (first, second))
            continue
        net = new_net()
        _set_net(ics[head.ic], head.index, net)
        _set_net(ics[tail.ic], tail.index, net)
        if link - SERIES_CHAINS < PULL_UPS:
            resistor_near(tail, (net, VCC))

    # -- decoupling capacitors fill the footprint count --------------------
    for c in range(FOOTPRINT_TOTAL - len(parts)):
        i, index = power_pins[c % len(power_pins)]
        ic = ics[i]
        dx, dy = ic.pads[index][1], ic.pads[index][2]
        angle = math.atan2(dy, dx) + rng.uniform(-0.4, 0.4)
        reach = math.hypot(dx, dy) + rng.uniform(1.8, 6.0)
        rotation = rng.choice((0, 90))
        w, h = (2.1, 1.2) if rotation == 0 else (1.2, 2.1)
        x, y = occupancy.place_near(
            ic.x + reach * math.cos(angle), ic.y + reach * math.sin(angle), w, h
        )
        parts.append(_passive(f"C{c + 1}", "C", x, y, rotation, (VCC, GND)))

    # IC pins no link uses stay unconnected.
    return parts


def render(parts: list[Part]) -> str:
    """The board as ``.kicad_pcb`` text."""
    nets = sorted({pad[5] for part in parts for pad in part.pads if pad[5]})
    number = {name: i + 1 for i, name in enumerate(nets)}
    out = [
        '(kicad_pcb (version 20240108) (generator "gen_dense_lattice_board")',
        "  (general (thickness 1.6))",
        '  (paper "A4")',
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal)',
        '    (44 "Edge.Cuts" user))',
        "  (setup (pad_to_mask_clearance 0))",
        '  (net 0 "")',
    ]
    out += [f'  (net {number[name]} "{name}")' for name in nets]
    for part in parts:
        out.append(f'  (footprint "{part.footprint}" (layer "F.Cu")')
        out.append(f"    (at {part.x:.3f} {part.y:.3f})")
        out.append(
            f'    (property "Reference" "{part.ref}" (at 0 0 0) (layer "F.Fab")'
            " (effects (font (size 0.5 0.5) (thickness 0.08))))"
        )
        out.append("    (attr smd)")
        for pad, dx, dy, w, h, net in part.pads:
            tail = f' (net {number[net]} "{net}")' if net else ""
            out.append(
                f'    (pad "{pad}" smd rect (at {dx:.3f} {dy:.3f}) (size {w:.3f} {h:.3f})'
                f' (layers "F.Cu" "F.Paste" "F.Mask"){tail})'
            )
        out.append("  )")
    out.append(
        f"  (gr_rect (start 0 0) (end {BOARD_W:g} {BOARD_H:g})"
        ' (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))'
    )
    for net, layer in ((GND, "In1.Cu"), (VCC, "In2.Cu")):
        out.append(
            f'  (zone (net {number[net]}) (net_name "{net}") (layer "{layer}")'
            " (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.2)"
            " (fill (thermal_gap 0.3) (thermal_bridge_width 0.3))"
            f" (polygon (pts (xy 0.5 0.5) (xy {BOARD_W - 0.5:g} 0.5)"
            f" (xy {BOARD_W - 0.5:g} {BOARD_H - 0.5:g}) (xy 0.5 {BOARD_H - 0.5:g}))))"
        )
    out.append(")")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=11962)
    args = parser.parse_args(argv)
    parts = build_board(args.seed)
    args.output.write_text(render(parts))
    nets = {pad[5] for part in parts for pad in part.pads} - {"", GND, VCC}
    print(f"{args.output}: {len(parts)} footprints, {len(nets)} signal nets (seed {args.seed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
