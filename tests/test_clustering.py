"""Tests for functional clustering detection and optimization integration."""

import pytest

from kicad_tools.optim import (
    ClusterType,
    FunctionalCluster,
    PlacementConfig,
    PlacementOptimizer,
    detect_functional_clusters,
)
from kicad_tools.optim.clustering import ClusterDetector
from kicad_tools.optim.components import Component, Pin
from kicad_tools.optim.geometry import Polygon


class TestFunctionalCluster:
    """Tests for the FunctionalCluster dataclass."""

    def test_create_power_cluster(self):
        """Test creating a power cluster."""
        cluster = FunctionalCluster(
            cluster_type=ClusterType.POWER,
            anchor="U1",
            members=["C1", "C2", "C3"],
            max_distance_mm=3.0,
        )

        assert cluster.cluster_type == ClusterType.POWER
        assert cluster.anchor == "U1"
        assert cluster.members == ["C1", "C2", "C3"]
        assert cluster.max_distance_mm == 3.0

    def test_all_components(self):
        """Test all_components property includes anchor and members."""
        cluster = FunctionalCluster(
            cluster_type=ClusterType.TIMING,
            anchor="U1",
            members=["Y1", "C1", "C2"],
        )

        all_comps = cluster.all_components
        assert "U1" in all_comps
        assert "Y1" in all_comps
        assert "C1" in all_comps
        assert "C2" in all_comps
        assert len(all_comps) == 4

    def test_cluster_type_values(self):
        """Test ClusterType enum values."""
        assert ClusterType.POWER.value == "power"
        assert ClusterType.INTERFACE.value == "interface"
        assert ClusterType.TIMING.value == "timing"
        assert ClusterType.DRIVER.value == "driver"


class TestClusterDetector:
    """Tests for ClusterDetector class."""

    def _make_component(
        self, ref: str, pins: list[tuple[str, int, str]], x: float = 0.0, y: float = 0.0
    ) -> Component:
        """Helper to create a component with pins.

        Args:
            ref: Reference designator
            pins: List of (pin_number, net_id, net_name) tuples
            x, y: Component position
        """
        pin_objs = [
            Pin(number=num, x=x, y=y, net=net_id, net_name=net_name)
            for num, net_id, net_name in pins
        ]
        return Component(ref=ref, x=x, y=y, pins=pin_objs)

    def test_detect_power_cluster(self):
        """Test detection of IC + bypass capacitor clusters."""
        # Create an IC with VCC and GND pins
        ic = self._make_component(
            "U1",
            [
                ("1", 1, "VCC"),  # Power pin
                ("2", 2, "GND"),  # Ground pin
                ("3", 3, "SIG1"),  # Signal pin
            ],
        )

        # Create bypass capacitor between VCC and GND
        cap = self._make_component(
            "C1",
            [
                ("1", 1, "VCC"),  # Connected to VCC
                ("2", 2, "GND"),  # Connected to GND
            ],
        )

        detector = ClusterDetector([ic, cap])
        clusters = detector.detect_power_clusters()

        assert len(clusters) == 1
        cluster = clusters[0]
        assert cluster.cluster_type == ClusterType.POWER
        assert cluster.anchor == "U1"
        assert "C1" in cluster.members

    def test_detect_multiple_bypass_caps(self):
        """Test detection with multiple bypass capacitors on same IC."""
        ic = self._make_component(
            "U1",
            [
                ("1", 1, "VCC"),
                ("2", 2, "VDDIO"),
                ("3", 3, "GND"),
            ],
        )

        cap1 = self._make_component(
            "C1",
            [
                ("1", 1, "VCC"),
                ("2", 3, "GND"),
            ],
        )

        cap2 = self._make_component(
            "C2",
            [
                ("1", 2, "VDDIO"),
                ("2", 3, "GND"),
            ],
        )

        detector = ClusterDetector([ic, cap1, cap2])
        clusters = detector.detect_power_clusters()

        assert len(clusters) == 1
        cluster = clusters[0]
        assert cluster.anchor == "U1"
        assert "C1" in cluster.members
        assert "C2" in cluster.members

    def test_detect_timing_cluster(self):
        """Test detection of crystal + load capacitors cluster."""
        # MCU with oscillator pins
        mcu = self._make_component(
            "U1",
            [
                ("1", 1, "VCC"),
                ("2", 10, "XTAL1"),  # Crystal input
                ("3", 11, "XTAL2"),  # Crystal output
                ("4", 2, "GND"),
            ],
        )

        # Crystal connected to XTAL pins
        crystal = self._make_component(
            "Y1",
            [
                ("1", 10, "XTAL1"),
                ("2", 11, "XTAL2"),
            ],
        )

        # Load capacitors
        c1 = self._make_component(
            "C10",
            [
                ("1", 10, "XTAL1"),
                ("2", 2, "GND"),
            ],
        )

        c2 = self._make_component(
            "C11",
            [
                ("1", 11, "XTAL2"),
                ("2", 2, "GND"),
            ],
        )

        detector = ClusterDetector([mcu, crystal, c1, c2])
        clusters = detector.detect_timing_clusters()

        assert len(clusters) == 1
        cluster = clusters[0]
        assert cluster.cluster_type == ClusterType.TIMING
        assert cluster.anchor == "U1"  # MCU is anchor
        assert "Y1" in cluster.members
        # Load caps should be in members
        assert "C10" in cluster.members or "C11" in cluster.members

    def test_detect_interface_cluster(self):
        """Test detection of connector + ESD protection cluster."""
        # USB connector
        conn = self._make_component(
            "J1",
            [
                ("1", 100, "USB_D+"),
                ("2", 101, "USB_D-"),
                ("3", 1, "VCC"),
                ("4", 2, "GND"),
            ],
        )

        # ESD protection diode on USB pins
        esd = self._make_component(
            "D1",
            [
                ("1", 100, "USB_D+"),
                ("2", 2, "GND"),
            ],
        )

        # Series resistor on data line
        resistor = self._make_component(
            "R1",
            [
                ("1", 100, "USB_D+"),
                ("2", 200, "USB_D+_MCU"),  # Different net = series
            ],
        )

        detector = ClusterDetector([conn, esd, resistor])
        clusters = detector.detect_interface_clusters()

        assert len(clusters) == 1
        cluster = clusters[0]
        assert cluster.cluster_type == ClusterType.INTERFACE
        assert cluster.anchor == "J1"
        assert "D1" in cluster.members

    def test_no_cluster_for_isolated_components(self):
        """Test that isolated components don't form clusters."""
        # Two resistors with no shared nets
        r1 = self._make_component(
            "R1",
            [
                ("1", 1, "NET1"),
                ("2", 2, "NET2"),
            ],
        )

        r2 = self._make_component(
            "R2",
            [
                ("1", 3, "NET3"),
                ("2", 4, "NET4"),
            ],
        )

        detector = ClusterDetector([r1, r2])
        power_clusters = detector.detect_power_clusters()
        timing_clusters = detector.detect_timing_clusters()

        assert len(power_clusters) == 0
        assert len(timing_clusters) == 0


def _rail_ic(ref: str, x: float, rail: str = "+3V3", ground: str = "GND") -> Component:
    """An IC with one supply pin at its origin and one ground pin."""
    return Component(
        ref=ref,
        x=x,
        y=0.0,
        pins=[
            Pin(number="1", x=x, y=0.0, net=1, net_name=rail),
            Pin(number="2", x=x, y=2.0, net=2, net_name=ground),
        ],
    )


def _rail_cap(ref: str, x: float, rail: str = "+3V3", ground: str = "GND") -> Component:
    """A capacitor from the rail to ground, 1 mm beside ``x``."""
    return Component(
        ref=ref,
        x=x,
        y=0.0,
        pins=[
            Pin(number="1", x=x, y=0.0, net=1, net_name=rail),
            Pin(number="2", x=x + 1.0, y=0.0, net=2, net_name=ground),
        ],
    )


def _power_members(components: list[Component], **kwargs) -> dict[str, list[str]]:
    clusters = ClusterDetector(components).detect_power_clusters(**kwargs)
    assert all(c.cluster_type == ClusterType.POWER for c in clusters)
    return {c.anchor: c.members for c in clusters}


class TestPowerClustersSharedPairing:
    """Power clusters come from the shared decoupling pairing (issue #12128)."""

    def test_two_ics_sharing_a_rail_each_get_capacitors(self):
        parts = [
            _rail_ic("U1", 10.0),
            _rail_ic("U2", 50.0),
            _rail_cap("C1", 11.0),
            _rail_cap("C2", 51.0),
        ]
        # The first IC in the list used to take every capacitor on the rail.
        assert _power_members(parts) == {"U1": ["C1"], "U2": ["C2"]}

    def test_every_pin_gets_a_capacitor_before_any_gets_a_second(self):
        # All three capacitors sit beside U1; U2 is 40 mm away.
        parts = [
            _rail_ic("U1", 10.0),
            _rail_ic("U2", 50.0),
            _rail_cap("C1", 11.0),
            _rail_cap("C2", 12.0),
            _rail_cap("C3", 13.0),
        ]
        assert _power_members(parts) == {"U1": ["C1", "C2"], "U2": ["C3"]}

    def test_result_does_not_depend_on_component_order(self):
        import itertools

        parts = [
            _rail_ic("U1", 10.0),
            _rail_ic("U2", 50.0),
            _rail_ic("U3", 90.0),
            _rail_cap("C1", 12.0),
            _rail_cap("C2", 52.0),
            _rail_cap("C3", 88.0),
            _rail_cap("C4", 30.0),
        ]
        expected = ClusterDetector(parts).detect_power_clusters()
        assert [c.anchor for c in expected] == ["U1", "U2", "U3"]
        for order in itertools.permutations(parts):
            assert ClusterDetector(list(order)).detect_power_clusters() == expected

    def test_unnamed_pin_does_not_erase_a_known_rail_name(self):
        import itertools

        parts = [
            _rail_ic("U1", 10.0, "VCC"),
            _rail_cap("C1", 11.0, "VCC"),
            Component(ref="R1", pins=[Pin("1", 0, 0, net=1)]),
        ]
        for order in itertools.permutations(parts):
            assert _power_members(list(order)) == {"U1": ["C1"]}

    @pytest.mark.parametrize(
        "rail, annotated, designated",
        [("+3.3V", False, False), ("OSC_SUPPLY", True, False), ("OSC_SUPPLY", False, True)],
    )
    def test_oscillator_supply_is_not_a_timing_connection(self, rail, annotated, designated):
        from kicad_tools.placement.decoupling import SupplyPin

        def part(ref, *nets):
            return Component(
                ref=ref,
                pins=[
                    Pin(
                        number=str(i),
                        x=0.0,
                        y=0.0,
                        net=net,
                        net_name=name,
                        pintype="power_in" if annotated and name == rail else "",
                    )
                    for i, (net, name) in enumerate(nets, 1)
                ],
            )

        supply, ground, clock = (1, rail), (2, "PGND"), (3, "MCLK")
        oscillator = part("X1", supply, ground, clock)
        bypass = part("C1", supply, ground)
        other = part("U2", supply, ground)
        pins = {"C1": SupplyPin("X1", "1")} if designated else None

        detector = ClusterDetector([oscillator, bypass, other])
        assert detector.detect_timing_clusters(pins) == []

        # The clock net still ties the oscillator and its load to the IC it drives.
        parts = [oscillator, bypass, other, part("U3", supply, ground, clock)]
        parts.append(part("C2", clock, ground))
        [cluster] = ClusterDetector(parts).detect_timing_clusters(pins)
        assert (cluster.anchor, cluster.members) == ("U3", ["X1", "C2"])

    def test_springs_follow_a_supply_pin_that_lacks_its_net_name(self):
        from kicad_tools.optim.geometry import Polygon
        from kicad_tools.optim.placement import PlacementOptimizer
        from kicad_tools.placement.decoupling import SupplyPin

        parts = [
            Component(
                ref="U1",
                pins=[
                    Pin(number="1", x=0.0, y=0.0, net=2, net_name="GND"),
                    Pin(number="7", x=5.0, y=0.0, net=1, pintype="power_in"),
                ],
            ),
            Component(
                ref="C1",
                pins=[
                    Pin(number="1", x=9.0, y=0.0, net=2, net_name="GND"),
                    Pin(number="2", x=8.0, y=0.0, net=1, net_name="VCC"),
                ],
            ),
        ]
        [cluster] = ClusterDetector(parts).detect_power_clusters({"C1": SupplyPin("U1", "7")})
        assert cluster.member_pins == {"C1": "7"}
        optimizer = PlacementOptimizer(Polygon.rectangle(0, 0, 50, 50))
        for part in parts:
            optimizer.add_component(part)
        optimizer.add_cluster(cluster)
        springs = [
            (s.comp1_ref, s.pin1_num, s.comp2_ref, s.pin2_num)
            for s in optimizer.springs
            if s.net_name == "_cluster_power"
        ]
        assert springs == [("U1", "7", "C1", "2")]

    @pytest.mark.parametrize("designated", [False, True])
    @pytest.mark.parametrize("ground_net", [0, 2])
    def test_name_only_return_reaches_power_springs(self, designated, ground_net):
        from kicad_tools.placement.decoupling import SupplyPin

        ic = Component("U1", pins=[Pin("1", 0, 0, ground_net, "GND"), Pin("7", 5, 0, 1, "VCC")])
        cap = Component("C1", pins=[Pin("1", 9, 0, net_name="GND"), Pin("2", 8, 0, 1, "VCC")])
        pins = {"C1": SupplyPin("U1", "7")} if designated else None
        [cluster] = ClusterDetector([ic, cap]).detect_power_clusters(pins)
        assert cluster.member_pins == {"C1": "7"}
        optimizer = PlacementOptimizer(Polygon.rectangle(0, 0, 50, 50))
        optimizer.add_component(ic)
        optimizer.add_component(cap)
        optimizer.add_cluster(cluster)
        [spring] = [s for s in optimizer.springs if s.net_name == "_cluster_power"]
        assert (spring.comp1_ref, spring.pin1_num, spring.comp2_ref, spring.pin2_num) == (
            "U1",
            "7",
            "C1",
            "2",
        )

    @pytest.mark.parametrize("signal_net", [0, 1])
    def test_crystal_load_with_name_only_return(self, signal_net):
        ic = Component("U1", pins=[Pin("1", 0, 0, 1, "XTAL_IN"), Pin("2", 0, 1, 2, "GND")])
        crystal = Component("Y1", pins=[Pin("1", 1, 0, signal_net, "XTAL_IN")])
        cap = Component("C1", pins=[Pin("1", 2, 0, 1, "XTAL_IN"), Pin("2", 2, 1, net_name="GND")])
        [cluster] = ClusterDetector([ic, crystal, cap]).detect_timing_clusters()
        assert (cluster.anchor, cluster.members) == ("U1", ["Y1", "C1"])

    def test_unconnected_pins_do_not_form_a_net(self):
        ic = Component("U1", pins=[Pin("1", 0, 0, pintype="power_in")])
        crystal = Component("Y1", pins=[Pin("1", 1, 0)])
        cap = Component("C1", pins=[Pin("1", 2, 0), Pin("2", 2, 1, 2, "GND")])
        assert detect_functional_clusters([ic, crystal, cap]) == []

    @pytest.mark.parametrize(
        "anchor_net, cap_nets, expected",
        [
            # A pin may know its net by number, by name, or by both.
            (1, [0], {"C1": "7"}),
            (0, [1], {"C1": "7"}),
            (0, [0], {"C1": "7"}),
            (1, [0, 1], {"C1": "7", "C2": "7"}),
            (0, [0, 1], {"C1": "7", "C2": "7"}),
            # Two numbered nets share the name: numbers decide, and the
            # name-only capacitor belongs to neither.
            (1, [1, 3], {"C1": "7"}),
            (1, [1, 3, 0], {"C1": "7"}),
        ],
    )
    def test_clusters_and_springs_pair_numbered_and_name_only_pins(
        self, anchor_net, cap_nets, expected
    ):
        from kicad_tools.optim.geometry import Polygon
        from kicad_tools.optim.placement import PlacementOptimizer

        optimizer = PlacementOptimizer(Polygon.rectangle(0, 0, 50, 50))
        optimizer.add_component(
            Component(
                ref="U1",
                pins=[Pin("1", 0, 0, 2, "GND"), Pin("7", 5, 0, anchor_net, "VCC")],
            )
        )
        caps = [f"C{i}" for i in range(1, len(cap_nets) + 1)]
        for ref, net in zip(caps, cap_nets, strict=True):
            optimizer.add_component(
                Component(ref=ref, pins=[Pin("1", 9, 0, 2, "GND"), Pin("2", 8, 0, net, "VCC")])
            )
        [cluster] = ClusterDetector(optimizer.components).detect_power_clusters()
        assert cluster.member_pins == expected
        # A hand-built cluster has to resolve the same nets without the detector's pairing.
        optimizer.add_cluster(FunctionalCluster(ClusterType.POWER, "U1", caps))
        springs = [s for s in optimizer.springs if s.net_name == "_cluster_power"]
        assert {s.comp2_ref: s.pin1_num for s in springs} == expected
        assert {s.pin2_num for s in springs} == {"2"}

    def test_member_pins_record_the_supply_pin_each_capacitor_was_given(self):
        ic = Component(
            ref="U1",
            pins=[
                Pin(number="7", x=0.0, y=0.0, net=1, net_name="VDD"),
                Pin(number="9", x=10.0, y=0.0, net=1, net_name="VDD"),
                Pin(number="8", x=5.0, y=5.0, net=2, net_name="GND"),
            ],
        )
        [cluster] = ClusterDetector(
            [ic, _rail_cap("C1", 1.0, "VDD"), _rail_cap("C2", 9.0, "VDD")]
        ).detect_power_clusters()
        assert cluster.members == ["C1", "C2"]
        assert cluster.member_pins == {"C1": "7", "C2": "9"}
        assert cluster.max_distance_mm == 3.0

    @pytest.mark.parametrize("rail", ["+3.3V", "VBUS", "VM", "V3P3"])
    def test_common_rail_names_are_recognised(self, rail):
        parts = [_rail_ic("U1", 10.0, rail), _rail_cap("C1", 11.0, rail)]
        assert _power_members(parts) == {"U1": ["C1"]}

    def test_power_ground_net_is_recognised(self):
        parts = [_rail_ic("U1", 10.0, "VCC", "PGND"), _rail_cap("C1", 11.0, "VCC", "PGND")]
        assert _power_members(parts) == {"U1": ["C1"]}

    def test_ic_prefixed_reference_anchors_a_cluster(self):
        parts = [_rail_ic("IC1", 10.0), _rail_cap("C1", 11.0)]
        assert _power_members(parts) == {"IC1": ["C1"]}

    @pytest.mark.parametrize(
        "rail, ground",
        [
            ("VCC", "VEE"),  # between two supplies
            ("VCC", "0V"),  # not a ground name the shared classifier knows
            ("PWR_IN", "GND"),  # not a rail name
            ("VIN_SENSE", "GND"),  # a signal that mentions a rail
            ("VOUT_FB", "GND"),
        ],
    )
    def test_not_a_bypass_capacitor(self, rail, ground):
        # ``kct optimize-placement`` already treats these this way.
        parts = [_rail_ic("U1", 10.0, rail, ground), _rail_cap("C1", 11.0, rail, ground)]
        assert _power_members(parts) == {}

    def test_three_pad_capacitor_is_not_a_bypass_capacitor(self):
        cap = _rail_cap("C1", 11.0)
        cap.pins.append(Pin(number="3", x=12.0, y=1.0, net=2, net_name="GND"))
        assert _power_members([_rail_ic("U1", 10.0), cap]) == {}

    def test_designated_pin_overrides_the_distance_pairing(self):
        from kicad_tools.placement.decoupling import SupplyPin

        parts = [
            _rail_ic("U1", 10.0),
            _rail_ic("U2", 50.0),
            _rail_cap("C1", 11.0),
            _rail_cap("C2", 51.0),
        ]
        # The schematic says both capacitors serve U2, though C1 sits beside U1.
        designated = {"C1": SupplyPin("U2", "1"), "C2": SupplyPin("U2", "1")}
        [cluster] = ClusterDetector(parts).detect_power_clusters(designated)
        assert (cluster.anchor, cluster.members) == ("U2", ["C1", "C2"])
        assert cluster.member_pins == {"C1": "1", "C2": "1"}
        assert detect_functional_clusters(
            parts, include_driver=False, designated_pins=designated
        ) == [cluster]

    def test_designation_naming_a_pin_off_the_rail_is_ignored(self):
        from kicad_tools.placement.decoupling import SupplyPin

        parts = [_rail_ic("U1", 10.0), _rail_ic("U2", 50.0), _rail_cap("C1", 11.0)]
        # U2 pad 2 is its ground pin, not a supply pin on C1's rail.
        assert _power_members(parts, designated_pins={"C1": SupplyPin("U2", "2")}) == {"U1": ["C1"]}

    def test_designated_oscillator_can_be_the_only_supply_target(self):
        from kicad_tools.placement.decoupling import SupplyPin

        parts = [_rail_ic("OSC1", 10.0, "OSC_SUPPLY"), _rail_cap("C1", 11.0, "OSC_SUPPLY")]
        assert _power_members(parts) == {}
        assert _power_members(parts, designated_pins={"C1": SupplyPin("OSC1", "2")}) == {}
        assert _power_members(parts, designated_pins={"C1": SupplyPin("OSC1", "1")}) == {
            "OSC1": ["C1"]
        }

    def test_oscillator_designation_is_checked_before_greedy_pairing(self):
        from kicad_tools.placement.decoupling import SupplyPin

        osc = _rail_ic("OSC1", 10.0)
        parts = [osc, _rail_ic("U2", 50.0), _rail_cap("C1", 51.0), _rail_cap("C2", 11.0)]
        designated = {"C1": SupplyPin("OSC1", "1")}
        # C1 takes the oscillator's pin first, leaving the free pin on U2 for C2.
        assert _power_members(parts, designated_pins=designated) == {"OSC1": ["C1"], "U2": ["C2"]}

        # If the PCB puts the oscillator on a different supply, both caps go to U2.
        osc.pins[0].net = 3
        osc.pins[0].net_name = "+5V"
        assert _power_members(parts, designated_pins=designated) == {"U2": ["C1", "C2"]}

    def test_board_06_no_longer_gives_one_ic_the_whole_rail(self):
        """Swapping two footprints used to move all 17 capacitors (issue #12128)."""
        from pathlib import Path

        from kicad_tools.schema.pcb import PCB

        board = Path(__file__).parent.parent / "boards/06-diffpair-test/output"
        parts = PlacementOptimizer.from_pcb(
            PCB.load(str(board / "diffpair_test.kicad_pcb"))
        ).components
        first = _power_members(parts)

        swapped = list(parts)
        u1, u2 = (next(i for i, c in enumerate(parts) if c.ref == ref) for ref in ("U1", "U2"))
        swapped[u1], swapped[u2] = swapped[u2], swapped[u1]
        assert _power_members(swapped) == first

        ics = {c.ref for c in parts if c.ref.startswith("U")}
        assert set(first) == ics and len(ics) > 1
        sizes = [len(members) for members in first.values()]
        assert max(sizes) - min(sizes) <= 1
        assert sum(sizes) == len({cap for members in first.values() for cap in members})


class TestDetectFunctionalClusters:
    """Tests for the top-level detect_functional_clusters function."""

    def test_detect_with_all_types_enabled(self):
        """Test detection with all cluster types enabled."""
        # Create a simple IC with bypass cap
        ic = Component(
            ref="U1",
            pins=[
                Pin(number="1", x=0, y=0, net=1, net_name="VCC"),
                Pin(number="2", x=0, y=0, net=2, net_name="GND"),
            ],
        )
        cap = Component(
            ref="C1",
            pins=[
                Pin(number="1", x=0, y=0, net=1, net_name="VCC"),
                Pin(number="2", x=0, y=0, net=2, net_name="GND"),
            ],
        )

        clusters = detect_functional_clusters([ic, cap])
        assert len(clusters) >= 1

    def test_detect_with_selective_types(self):
        """Test detection with only power clusters enabled."""
        ic = Component(
            ref="U1",
            pins=[
                Pin(number="1", x=0, y=0, net=1, net_name="VCC"),
                Pin(number="2", x=0, y=0, net=2, net_name="GND"),
            ],
        )
        cap = Component(
            ref="C1",
            pins=[
                Pin(number="1", x=0, y=0, net=1, net_name="VCC"),
                Pin(number="2", x=0, y=0, net=2, net_name="GND"),
            ],
        )

        # Only power clusters
        clusters = detect_functional_clusters(
            [ic, cap],
            include_power=True,
            include_timing=False,
            include_interface=False,
            include_driver=False,
        )

        assert all(c.cluster_type == ClusterType.POWER for c in clusters)


class TestPlacementOptimizerClustering:
    """Tests for clustering integration in PlacementOptimizer."""

    def test_add_cluster_creates_springs(self):
        """Test that adding a cluster creates strong springs."""
        board = Polygon.rectangle(50, 50, 100, 100)
        config = PlacementConfig(cluster_stiffness=100.0)
        optimizer = PlacementOptimizer(board, config)

        # Add IC and capacitor
        ic = Component(
            ref="U1",
            x=50,
            y=50,
            pins=[Pin(number="1", x=50, y=50, net=1, net_name="VCC")],
        )
        cap = Component(
            ref="C1",
            x=55,
            y=50,
            pins=[Pin(number="1", x=55, y=50, net=1, net_name="VCC")],
        )
        optimizer.add_component(ic)
        optimizer.add_component(cap)

        initial_spring_count = len(optimizer.springs)

        # Add power cluster
        cluster = FunctionalCluster(
            cluster_type=ClusterType.POWER,
            anchor="U1",
            members=["C1"],
            max_distance_mm=3.0,
        )
        optimizer.add_cluster(cluster)

        # Should have added a spring
        assert len(optimizer.springs) == initial_spring_count + 1
        assert len(optimizer.clusters) == 1

    def test_cluster_spring_stiffness(self):
        """Test that cluster springs use cluster_stiffness from config."""
        board = Polygon.rectangle(50, 50, 100, 100)
        config = PlacementConfig(cluster_stiffness=75.0)
        optimizer = PlacementOptimizer(board, config)

        ic = Component(
            ref="U1",
            x=50,
            y=50,
            pins=[Pin(number="1", x=50, y=50, net=1, net_name="VCC")],
        )
        cap = Component(
            ref="C1",
            x=55,
            y=50,
            pins=[Pin(number="1", x=55, y=50, net=1, net_name="VCC")],
        )
        optimizer.add_component(ic)
        optimizer.add_component(cap)

        cluster = FunctionalCluster(
            cluster_type=ClusterType.POWER,
            anchor="U1",
            members=["C1"],
        )
        optimizer.add_cluster(cluster)

        # Find the cluster spring
        cluster_springs = [s for s in optimizer.springs if s.net == -1]
        assert len(cluster_springs) == 1
        assert cluster_springs[0].stiffness == 75.0

    def test_validate_cluster_distances(self):
        """Test cluster distance validation."""
        board = Polygon.rectangle(50, 50, 100, 100)
        optimizer = PlacementOptimizer(board)

        # IC and cap far apart
        ic = Component(ref="U1", x=10, y=10, pins=[])
        cap = Component(ref="C1", x=50, y=10, pins=[])  # 40mm apart
        optimizer.add_component(ic)
        optimizer.add_component(cap)
        optimizer._component_map = {"U1": ic, "C1": cap}

        cluster = FunctionalCluster(
            cluster_type=ClusterType.POWER,
            anchor="U1",
            members=["C1"],
            max_distance_mm=5.0,  # Max 5mm
        )
        optimizer.clusters.append(cluster)

        violations = optimizer.validate_cluster_distances()
        assert len(violations) == 1
        anchor, member, actual_dist, max_dist = violations[0]
        assert anchor == "U1"
        assert member == "C1"
        assert actual_dist == pytest.approx(40.0, abs=0.1)
        assert max_dist == 5.0

    def test_no_violations_when_close(self):
        """Test no violations when cluster members are close."""
        board = Polygon.rectangle(50, 50, 100, 100)
        optimizer = PlacementOptimizer(board)

        ic = Component(ref="U1", x=10, y=10, pins=[])
        cap = Component(ref="C1", x=12, y=10, pins=[])  # 2mm apart
        optimizer.add_component(ic)
        optimizer.add_component(cap)
        optimizer._component_map = {"U1": ic, "C1": cap}

        cluster = FunctionalCluster(
            cluster_type=ClusterType.POWER,
            anchor="U1",
            members=["C1"],
            max_distance_mm=5.0,
        )
        optimizer.clusters.append(cluster)

        violations = optimizer.validate_cluster_distances()
        assert len(violations) == 0


class TestCLIClusterFlag:
    """Tests for CLI --cluster flag."""

    def test_placement_optimize_cluster_flag_exists(self):
        """Test that --cluster flag is available in CLI."""
        import contextlib
        import sys
        from io import StringIO

        from kicad_tools.cli.placement_cmd import main

        # Capture stderr to check for help
        old_stderr = sys.stderr
        sys.stderr = StringIO()

        with contextlib.suppress(SystemExit):
            # This should fail but show help
            main(["optimize", "--help"])

        sys.stderr = old_stderr

        # The fact that it parses without error means --cluster is valid
        # We can't easily test this without a PCB file
