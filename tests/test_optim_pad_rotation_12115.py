"""The placement optimizer puts pins where KiCad puts the pads (issue #12115).

Every check compares against the pad position KiCad uses for a rotated
footprint -- ``core.geometry.rotate_pad_offset``, which ``PCB.get_pad_position``
also calls -- never against another copy of the optimizer's own transform:
Python and C++ scoring used to agree with each other while both turned pins the
wrong way.
"""

from __future__ import annotations

import math

import pytest

from kicad_tools.core.geometry import rotate_pad_offset
from kicad_tools.optim import PlacementOptimizer, bottom_up_placement
from kicad_tools.optim.components import Component, Pin, Spring
from kicad_tools.optim.config import PlacementConfig
from kicad_tools.optim.evolutionary import (
    _PLACEMENT_CPP_AVAILABLE,
    Individual,
    _evaluate_fitness_worker_cpp,
    _evaluate_fitness_worker_python,
    _EvaluationContext,
)
from kicad_tools.optim.geometry import Polygon, Vector2D
from kicad_tools.optim.signal_integrity import PlacementSIAnalyzer, _compute_net_length
from kicad_tools.schema.pcb import PCB

# ref -> ((x, y), rotation).  90/180/270 are what the optimizer writes; 45 also
# covers an angle the physics passes through.
PARTS = {
    "U1": ((20.0, 15.0), 90.0),
    "U2": ((50.0, 15.0), 180.0),
    "U3": ((20.0, 40.0), 270.0),
    "U4": ((50.0, 40.0), 0.0),
    "U5": ((65.0, 28.0), 45.0),
}
# Off-centre pads with distinct x and y, so a turn the wrong way lands elsewhere
# (a pad on an axis hides the error at 180 degrees).  Pad 3 has a net of its own
# on every part, so the gap between two such nets spans two footprints.
PADS = {"1": ((3.0, 1.0), "SIG1"), "2": ((-2.0, 0.5), "SIG2"), "3": ((0.5, -4.0), "ONLY_{ref}")}
NETS = {"SIG1": 1, "SIG2": 2} | {f"ONLY_{ref}": 3 + i for i, ref in enumerate(PARTS)}


def _board_text() -> str:
    footprints = []
    for ref, ((x, y), rotation) in PARTS.items():
        pads = "\n".join(
            f'    (pad "{number}" smd rect (at {px} {py} {rotation}) (size 0.6 0.6) '
            f'(layers "F.Cu") (net {NETS[net.format(ref=ref)]} "{net.format(ref=ref)}"))'
            for number, ((px, py), net) in PADS.items()
        )
        footprints.append(
            f'  (footprint "Custom_{ref}"\n    (layer "F.Cu")\n    (at {x} {y} {rotation})\n'
            f'    (attr smd)\n    (property "Reference" "{ref}")\n'
            f'    (property "Value" "ASYM")\n{pads}\n  )'
        )
    nets = "\n".join(f'  (net {number} "{name}")' for name, number in NETS.items())
    return f"""(kicad_pcb
  (version 20240108)
  (generator "test")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
{nets}
  (gr_line (start 0 0) (end 80 0) (layer "Edge.Cuts") (stroke (width 0.1)))
  (gr_line (start 80 0) (end 80 60) (layer "Edge.Cuts") (stroke (width 0.1)))
  (gr_line (start 80 60) (end 0 60) (layer "Edge.Cuts") (stroke (width 0.1)))
  (gr_line (start 0 60) (end 0 0) (layer "Edge.Cuts") (stroke (width 0.1)))
{chr(10).join(footprints)}
)
"""


@pytest.fixture
def board_path(tmp_path):
    path = tmp_path / "rotated.kicad_pcb"
    path.write_text(_board_text())
    return path


def _pad_positions(pcb: PCB) -> dict[tuple[str, str], tuple[float, float]]:
    """Where KiCad puts every pad of ``pcb``."""
    positions = {}
    for footprint in pcb.footprints:
        for pad in footprint.pads:
            dx, dy = rotate_pad_offset(*pad.position, footprint.rotation)
            position = (footprint.position[0] + dx, footprint.position[1] + dy)
            assert pcb.get_pad_position(footprint.reference, pad.number) == position
            positions[footprint.reference, pad.number] = position
    return positions


def _pin_positions(components: list[Component]) -> dict[tuple[str, str], tuple[float, float]]:
    return {(comp.ref, pin.number): (pin.x, pin.y) for comp in components for pin in comp.pins}


def _assert_same_positions(actual, expected):
    assert actual.keys() == expected.keys()
    for key, position in expected.items():
        assert actual[key] == pytest.approx(position, abs=1e-9), key


def _wire_length(positions, springs) -> float:
    return sum(math.dist(positions[a], positions[b]) for a, b in springs)


class TestLoadedPins:
    def test_fixture_matches_pcbnew(self, board_path):
        # pcbnew puts local (2, 0) of a footprint at 90 degrees 2 mm towards -y
        # (issue #3739), so local (3, 1) of U1 lands at (+1, -3) from its origin.
        assert PCB.load(board_path).get_pad_position("U1", "1") == pytest.approx((21.0, 12.0))

    def test_from_pcb_places_every_pin_on_its_pad(self, board_path):
        pcb = PCB.load(board_path)
        optimizer = PlacementOptimizer.from_pcb(pcb)

        _assert_same_positions(_pin_positions(optimizer.components), _pad_positions(pcb))

    def test_reported_wire_length_is_measured_between_pads(self, board_path):
        pcb = PCB.load(board_path)
        optimizer = PlacementOptimizer.from_pcb(pcb)
        pads = _pad_positions(pcb)
        springs = [
            ((s.comp1_ref, s.pin1_num), (s.comp2_ref, s.pin2_num)) for s in optimizer.springs
        ]

        assert springs
        assert optimizer.total_wire_length() == pytest.approx(_wire_length(pads, springs))

    def test_bottom_up_loader_places_every_pin_on_its_pad(self, board_path, monkeypatch):
        pcb = PCB.load(board_path)
        loaded = []
        monkeypatch.setattr(
            bottom_up_placement,
            "place_hierarchical",
            lambda components, board, config: loaded.extend(components),
        )

        bottom_up_placement.place_hierarchical_from_pcb(pcb)

        _assert_same_positions(_pin_positions(loaded), _pad_positions(pcb))


class TestTurnedPins:
    @pytest.mark.parametrize("turn", [90.0, 180.0, 270.0, 45.0])
    def test_saved_pads_are_where_the_optimizer_put_its_pins(self, board_path, tmp_path, turn):
        pcb = PCB.load(board_path)
        optimizer = PlacementOptimizer.from_pcb(pcb)
        for comp in optimizer.components:
            comp.x += 1.5
            comp.y -= 0.5
            comp.rotation = (comp.rotation + turn) % 360
            comp.update_pin_positions()

        assert optimizer.write_to_pcb(pcb) == len(PARTS)
        saved_path = tmp_path / "turned.kicad_pcb"
        pcb.save(saved_path)
        saved = PCB.load(saved_path)

        for ref, ((x, y), rotation) in PARTS.items():
            footprint = saved.get_footprint(ref)
            assert footprint.position == pytest.approx((x + 1.5, y - 0.5))
            assert footprint.rotation % 360 == pytest.approx((rotation + turn) % 360)
        _assert_same_positions(_pin_positions(optimizer.components), _pad_positions(saved))

    @pytest.mark.parametrize("rotation", [0.0, 20.0, 90.0, 180.0, 270.0])
    def test_pin_offsets_survive_a_round_trip(self, rotation):
        comp = Component(
            ref="U1", x=10.0, y=5.0, rotation=rotation, pins=[Pin(number="1", x=13.0, y=6.0)]
        )
        local = rotate_pad_offset(3.0, 1.0, -rotation)

        comp.rotation = 0.0
        comp.update_pin_positions()

        assert (comp.pins[0].x, comp.pins[0].y) == pytest.approx((10.0 + local[0], 5.0 + local[1]))

    def test_outline_turns_with_the_pins(self):
        # A corner of the outline and a pin at the same local offset stay
        # together at an angle where the two directions differ.
        comp = Component(ref="U1", x=10.0, y=5.0, width=6.0, height=2.0)
        comp.pins = [Pin(number="1", x=13.0, y=6.0)]
        comp._compute_pin_offsets()
        comp.rotation = 30.0
        comp.update_pin_positions()

        corners = [(v.x, v.y) for v in comp.outline().vertices]
        expected = rotate_pad_offset(3.0, 1.0, 30.0)

        assert (comp.pins[0].x, comp.pins[0].y) == pytest.approx(
            (10 + expected[0], 5 + expected[1])
        )
        assert corners[2] == pytest.approx((comp.pins[0].x, comp.pins[0].y))


def _scoring_context(pcb: PCB, optimizer: PlacementOptimizer) -> _EvaluationContext:
    """Fitness = 1000 - wire length, with every other term switched off."""
    components = {
        comp.ref: (
            comp.x,
            comp.y,
            comp.rotation,
            comp.width,
            comp.height,
            [
                (ox, oy, pin.number)
                for pin, (ox, oy) in zip(comp.pins, comp._pin_offsets, strict=True)
            ],
        )
        for comp in optimizer.components
    }
    return _EvaluationContext(
        components=components,
        springs=[(s.comp1_ref, s.pin1_num, s.comp2_ref, s.pin2_num) for s in optimizer.springs],
        board_vertices=[(0.0, 0.0), (80.0, 0.0), (80.0, 60.0), (0.0, 60.0)],
        board_bounds=(0.0, 0.0, 80.0, 60.0),
        wire_length_weight=1.0,
        conflict_weight=0.0,
        routability_weight=0.0,
        boundary_violation_weight=0.0,
        pin_alignment_weight=0.0,
        pin_alignment_tolerance=0.5,
    )


SCORERS = [
    pytest.param(_evaluate_fitness_worker_python, id="python"),
    pytest.param(
        _evaluate_fitness_worker_cpp,
        id="cpp",
        marks=pytest.mark.skipif(
            not _PLACEMENT_CPP_AVAILABLE, reason="C++ placement backend not available"
        ),
    ),
]


class TestEvolutionaryScoring:
    @pytest.mark.parametrize("scorer", SCORERS)
    @pytest.mark.parametrize("turn", [0.0, 90.0, 180.0, 270.0, 45.0])
    def test_candidate_is_scored_at_the_pads_it_would_save(
        self, board_path, tmp_path, scorer, turn
    ):
        pcb = PCB.load(board_path)
        optimizer = PlacementOptimizer.from_pcb(pcb)
        context = _scoring_context(pcb, optimizer)
        candidate = Individual(
            positions={ref: (x + 1.5, y - 0.5) for ref, ((x, y), _) in PARTS.items()},
            rotations={ref: (rotation + turn) % 360 for ref, (_, rotation) in PARTS.items()},
        )

        fitness = scorer((candidate, context))

        for ref, (x, y) in candidate.positions.items():
            assert pcb.update_footprint_position(ref, x, y, candidate.rotations[ref])
        saved_path = tmp_path / "candidate.kicad_pcb"
        pcb.save(saved_path)
        pads = _pad_positions(PCB.load(saved_path))
        springs = [((c1, p1), (c2, p2)) for c1, p1, c2, p2 in context.springs]
        assert springs
        assert 1000.0 - fitness == pytest.approx(_wire_length(pads, springs), abs=1e-9)


def _spring_pair(rotation: float) -> PlacementOptimizer:
    """One movable part at ``rotation`` tied to a fixed part by a single spring."""
    config = PlacementConfig(rotation_stiffness=0.0)
    optimizer = PlacementOptimizer(Polygon.rectangle(50.0, 50.0, 100.0, 100.0), config)
    part = Component(
        ref="U1", x=40.0, y=50.0, width=8.0, height=3.0, pins=[Pin(number="1", x=43.0, y=51.0)]
    )
    part.rotation = rotation
    part.update_pin_positions()
    anchor = Component(
        ref="J1", x=60.0, y=42.0, width=2.0, height=2.0, fixed=True, pins=[Pin("1", 60.0, 42.0)]
    )
    optimizer.add_component(part)
    optimizer.add_component(anchor)
    optimizer.springs.append(Spring("U1", "1", "J1", "1", stiffness=2.5, rest_length=1.0))
    return optimizer


def _turn(comp: Component, rotation: float) -> None:
    comp.rotation = rotation
    comp.update_pin_positions()


def _energy_slope(optimizer: PlacementOptimizer, ref: str) -> float:
    """d(energy)/d(rotation), per radian, by central difference."""
    comp = optimizer._component_map[ref]
    rotation = comp.rotation
    step = 1e-4
    _turn(comp, rotation + step)
    above = optimizer.compute_energy()
    _turn(comp, rotation - step)
    below = optimizer.compute_energy()
    _turn(comp, rotation)
    return (above - below) / math.radians(2 * step)


class TestTorqueDirection:
    @pytest.mark.parametrize("rotation", [20.0, 110.0, 250.0])
    def test_spring_torque_is_the_negative_energy_slope(self, rotation):
        optimizer = _spring_pair(rotation)
        slope = _energy_slope(optimizer, "U1")

        assert abs(slope) > 1.0
        assert optimizer.compute_torques()["U1"] == pytest.approx(-slope, rel=1e-6)

    @pytest.mark.parametrize("rotation", [20.0, 110.0, 250.0])
    def test_spring_adds_the_negative_energy_slope_to_the_total_torque(self, rotation):
        optimizer = _spring_pair(rotation)
        slope = _energy_slope(optimizer, "U1")
        _, with_spring = optimizer.compute_forces_and_torques()
        optimizer.springs.clear()
        _, without_spring = optimizer.compute_forces_and_torques()

        assert with_spring["U1"] - without_spring["U1"] == pytest.approx(-slope, rel=1e-6)

    def test_following_the_spring_torque_shortens_the_wire(self):
        optimizer = _spring_pair(20.0)
        part = optimizer._component_map["U1"]
        before = optimizer.total_wire_length()

        _turn(part, part.rotation + math.copysign(1.0, optimizer.compute_torques()["U1"]))

        assert optimizer.total_wire_length() < before

    @pytest.mark.parametrize("use_cpp", [False, True])
    def test_keepout_and_neighbour_torque_match_the_work_done_on_the_outline(self, use_cpp):
        # The repulsion acts on sample points of the outline.  Turning the part
        # moves those points, and the torque on ``rotation`` is the work the
        # forces do per radian of that turn.
        optimizer = _spring_pair(25.0)
        if use_cpp and not optimizer._cpp_force_available:
            pytest.skip("C++ placement backend not available")
        optimizer._cpp_force_available = use_cpp
        optimizer.springs.clear()
        part = optimizer._component_map["U1"]
        neighbour = optimizer._component_map["J1"]
        neighbour.x, neighbour.y = 45.0, 53.5
        keepout = optimizer.add_keepout(Polygon.circle(36.0, 47.0, 1.0), charge_multiplier=3.0)
        _, torques = optimizer.compute_forces_and_torques()

        sources = [(edge, 1.0) for edge in neighbour.outline().edges()]
        sources += [(edge, keepout.charge_multiplier) for edge in keepout.outline.edges()]
        expected = _work_per_radian(optimizer, part, sources)

        optimizer.components.remove(neighbour)
        optimizer.keepouts.clear()
        _, alone = optimizer.compute_forces_and_torques()

        assert abs(expected) > 1.0
        assert torques["U1"] - alone["U1"] == pytest.approx(expected, rel=1e-6)


def _outline_samples(comp: Component, count: int) -> list[tuple[Vector2D, float]]:
    """Sample points along the outline, each with the edge length it stands for."""
    samples = []
    for start, end in comp.outline().edges():
        edge = end - start
        for i in range(count):
            samples.append((start + edge * ((i + 0.5) / count), edge.magnitude() / count))
    return samples


def _work_per_radian(optimizer: PlacementOptimizer, comp: Component, sources) -> float:
    """Work the repulsion from ``sources`` does on ``comp`` per radian of rotation."""
    count = optimizer.config.edge_samples
    rotation = comp.rotation
    step = 1e-4
    samples = _outline_samples(comp, count)
    _turn(comp, rotation + step)
    above = _outline_samples(comp, count)
    _turn(comp, rotation - step)
    below = _outline_samples(comp, count)
    _turn(comp, rotation)

    work = 0.0
    for (point, length), (ahead, _), (behind, _) in zip(samples, above, below, strict=True):
        travel = (ahead - behind) / math.radians(2 * step)
        for (start, end), multiplier in sources:
            force = optimizer.compute_edge_to_point_force(
                point, start, end, optimizer.config.charge_density * length
            )
            work += force.dot(travel) * multiplier
    return work


class TestSignalIntegrityEstimates:
    def test_net_length_is_measured_between_pads(self, board_path):
        pcb = PCB.load(board_path)
        pads = [position for (_, number), position in _pad_positions(pcb).items() if number == "1"]
        cx = sum(x for x, _ in pads) / len(pads)
        cy = sum(y for _, y in pads) / len(pads)

        assert _compute_net_length(pcb, "SIG1") == pytest.approx(
            sum(abs(x - cx) + abs(y - cy) for x, y in pads)
        )

    def test_net_spacing_is_measured_between_pads(self, board_path):
        pcb = PCB.load(board_path)
        pads = _pad_positions(pcb)

        spacing, _ = PlacementSIAnalyzer(pcb)._estimate_net_geometry("ONLY_U1", "ONLY_U3")

        assert spacing == pytest.approx(math.dist(pads["U1", "3"], pads["U3", "3"]))
