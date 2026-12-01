"""Operating loops: a return that leaves the board through a harness (Issue #11176).

A load's neutral carries exactly what its line carries, but the return can
leave the board: two PCB spans on different nets, joined by an insulated
wire. No net matching recovers that topology, so before this issue a return
declared at its continuous rating passed while the loop's pulsed RMS went
unchecked. The ``loops`` section of the current-paths sidecar lets the
designer declare the loop once -- its waveform, the forward and return
chains, the external conductors and where the return divides -- and
:class:`~kicad_tools.validate.rules.path_ampacity.PathAmpacityRule` judges
every PCB span at that waveform.

The fixture is the issue's synthetic controller on 2 oz copper: a 15 A
generator with 30 A of stored-energy support at 20 % duty, so the outlet
line and both return spans carry 15.1 A between pulses and 45 A during
them, 24.2365 A RMS. The return runs J2.2 -> J2.4 on net ``RETOUT``,
through the ``NEUTRAL_HARNESS`` wire to J1.4, then J1.4 -> J1.2 on net
``RETMAIN``, where it divides into the generator and storage branches.
Protective earth is absent, as in the issue. The return spans are 7.0 mm
wide: enough for 15 A (6.29 mm), not for 24.24 A RMS (12.20 mm).
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path

import pytest

from kicad_tools.physics.ampacity import adiabatic_fusing_current
from kicad_tools.router.current_paths import (
    CurrentPathSpec,
    ExternalConductor,
    LoopDivision,
    LoopSection,
    OperatingLoop,
    PathEndpoint,
    dump_current_path_specs,
    parse_current_path_sidecar,
)
from kicad_tools.schema.pcb import PCB
from kicad_tools.validate.rules.path_ampacity import PathAmpacityRule
from tests.test_path_ampacity_check import _design_rules_2oz

BASE_A = 15.1
PEAK_A = 45.0
DUTY = 0.2
RMS_A = math.sqrt(DUTY * PEAK_A**2 + (1 - DUTY) * BASE_A**2)  # 24.2365 A
#: Wide enough for 15 A but not for the loop's RMS (IPC-2221, 2 oz external).
RETURN_WIDTH_MM = 7.0
FORWARD_WIDTH_MM = 13.0


# --------------------------------------------------------------------------
# Fixture: the issue's controller
# --------------------------------------------------------------------------


def _connector(pcb: PCB, ref: str, pads: list[tuple[str, float, float, str]]) -> None:
    """A through-hole connector whose pads sit at absolute board positions."""
    from kicad_tools.schema.pcb import Footprint, Pad

    footprints = pcb._footprints
    origin = pads[0][1:3]
    fp_pads = []
    for number, x, y, net in pads:
        net_obj = pcb.add_net(net)
        fp_pads.append(
            Pad(
                number=number,
                type="thru_hole",
                shape="circle",
                position=(x - origin[0], y - origin[1]),
                size=(1.0, 1.0),
                layers=["*.Cu"],
                net_number=net_obj.number,
                net_name=net,
                drill=0.5,
            )
        )
    footprints.append(
        Footprint(
            name="TH:Conn",
            layer="F.Cu",
            position=origin,
            rotation=0.0,
            reference=ref,
            value="CONN",
            pads=fp_pads,
        )
    )


def _controller_pcb(*, return_width: float = RETURN_WIDTH_MM) -> PCB:
    """J1 (source side) and J2 (load side); the neutral returns through a harness.

    Nets: ``/OUTLET`` (J1.1 -> J2.1), ``/RETOUT`` (J2.2 -> J2.4) and
    ``/RETMAIN`` (J1.4 -> J1.2, then J1.2 -> J1.3 and J1.5 -> J1.2). The
    ``RETOUT`` and ``RETMAIN`` copper never touches on the board.
    """
    pcb = PCB.create(width=200, height=120, center=False)
    _connector(
        pcb,
        "J1",
        [
            ("1", 20.0, 30.0, "/OUTLET"),
            ("2", 20.0, 90.0, "/RETMAIN"),
            ("3", 20.0, 110.0, "/RETMAIN"),
            ("4", 20.0, 60.0, "/RETMAIN"),
            ("5", 60.0, 110.0, "/RETMAIN"),
        ],
    )
    _connector(
        pcb,
        "J2",
        [
            ("1", 180.0, 30.0, "/OUTLET"),
            ("2", 180.0, 90.0, "/RETOUT"),
            ("4", 180.0, 60.0, "/RETOUT"),
        ],
    )
    pcb.add_trace(("J1", "1"), (180.0, 30.0), width=FORWARD_WIDTH_MM, layer="F.Cu", net="/OUTLET")
    pcb.add_trace(("J2", "2"), (180.0, 60.0), width=return_width, layer="F.Cu", net="/RETOUT")
    pcb.add_trace(("J1", "4"), (20.0, 90.0), width=return_width, layer="F.Cu", net="/RETMAIN")
    pcb.add_trace(("J1", "2"), (20.0, 110.0), width=return_width, layer="F.Cu", net="/RETMAIN")
    pcb.add_trace(("J1", "5"), (20.0, 90.0), width=return_width, layer="F.Cu", net="/RETMAIN")
    return pcb


def _waveform(continuous_a: float, pulsed_a: float | None = None, duty: float | None = None):
    if pulsed_a is None:
        return {"continuous_a": continuous_a}
    return {
        "continuous_a": continuous_a,
        "pulsed_a": pulsed_a,
        "duty_cycle": duty,
        "pulse_duration_s": 0.0005,
    }


def _path(name: str, net: str, source: str, sink: str, **waveform) -> CurrentPathSpec:
    return CurrentPathSpec(
        name=name,
        net_name=net,
        source=PathEndpoint(*source.split(".")),
        sink=PathEndpoint(*sink.split(".")),
        **waveform,
    )


def _outlet_line(**waveform) -> CurrentPathSpec:
    return _path("OUTLET_LINE", "/OUTLET", "J1.1", "J2.1", **waveform)


def _ret_out(**waveform) -> CurrentPathSpec:
    return _path("RET_OUT", "/RETOUT", "J2.2", "J2.4", **waveform)


def _ret_main(**waveform) -> CurrentPathSpec:
    return _path("RET_MAIN", "/RETMAIN", "J1.4", "J1.2", **waveform)


def _gen_neutral(current_a: float = BASE_A) -> CurrentPathSpec:
    return _path("GEN_NEUTRAL", "/RETMAIN", "J1.2", "J1.3", continuous_a=current_a)


def _store_neutral(pulsed_a: float = PEAK_A - BASE_A) -> CurrentPathSpec:
    return _path(
        "STORE_NEUTRAL",
        "/RETMAIN",
        "J1.5",
        "J1.2",
        continuous_a=0.01,
        pulsed_a=pulsed_a,
        duty_cycle=DUTY,
        pulse_duration_s=0.0005,
    )


def _harness(
    source: str = "J2.4", sink: str = "J1.4", rating_a: float | None = 60.0
) -> ExternalConductor:
    return ExternalConductor(
        name="NEUTRAL_HARNESS",
        source=PathEndpoint(*source.split(".")),
        sink=PathEndpoint(*sink.split(".")),
        rating_a=rating_a,
    )


def _loop(
    *,
    forward: tuple[LoopSection, ...] | None = None,
    return_sections: tuple[LoopSection, ...] | None = None,
    conductor: ExternalConductor | None = None,
    division: LoopDivision | None = None,
    **waveform,
) -> OperatingLoop:
    full = {
        "continuous_a": BASE_A,
        "pulsed_a": PEAK_A,
        "duty_cycle": DUTY,
        "pulse_duration_s": 0.0005,
    }
    full.update(waveform)
    if forward is None:
        forward = (LoopSection(path="OUTLET_LINE", direction="forward"),)
    if return_sections is None:
        return_sections = (
            LoopSection(path="RET_OUT", direction="forward"),
            LoopSection(conductor="NEUTRAL_HARNESS"),
            LoopSection(path="RET_MAIN", direction="forward"),
        )
    if division is None:
        division = LoopDivision(
            at=PathEndpoint("J1", "2"), branches=("GEN_NEUTRAL", "STORE_NEUTRAL")
        )
    conductors = () if conductor is None else (conductor,)
    return OperatingLoop(
        name="OUTLET",
        forward=forward,
        return_sections=return_sections,
        division=division,
        conductors=conductors,
        **full,
    )


def _full_paths(**overrides) -> list[CurrentPathSpec]:
    """Every span declared at the loop's full waveform: the manual control."""
    specs = [
        _outlet_line(**_waveform(BASE_A, PEAK_A, DUTY)),
        _ret_out(**overrides.get("ret_out", _waveform(BASE_A, PEAK_A, DUTY))),
        _ret_main(**overrides.get("ret_main", _waveform(BASE_A, PEAK_A, DUTY))),
        _gen_neutral(),
        _store_neutral(),
    ]
    return specs


#: The #11329 probe: one long pulse that fuses the 7 mm return spans (limit
#: ~40.8 A) and not the 13 mm outlet line, declared alike by the loop and paths.
MATCHED_PULSE = {
    "continuous_a": 1.0,
    "pulsed_a": 45.0,
    "duty_cycle": 0.001,
    "pulse_duration_s": 12.0,
}


def _matched_pulse_specs(**section_waveforms) -> list[CurrentPathSpec]:
    """Every PCB section of the loop declared at the loop's own waveform.

    ``ret_out``/``ret_main`` keyword arguments override the return spans'
    declaration.
    """
    returns = {"ret_out": MATCHED_PULSE, "ret_main": MATCHED_PULSE, **section_waveforms}
    return [
        _outlet_line(**MATCHED_PULSE),
        _ret_out(**returns["ret_out"]),
        _ret_main(**returns["ret_main"]),
        _gen_neutral(),
        _store_neutral(),
    ]


def _check(pcb: PCB, specs: list[CurrentPathSpec], loops: list[OperatingLoop] | None = None):
    rule = PathAmpacityRule(specs=specs, loops=loops)
    results = rule.check(pcb, _design_rules_2oz())
    return rule, results


def _loop_findings(results, severity: str) -> list:
    return [v for v in getattr(results, severity) if v.message.startswith("Operating loop")]


def _width_errors(results) -> list:
    return [
        e
        for e in results.errors
        if "too narrow for" in e.message and "Operating case" not in e.message
    ]


# --------------------------------------------------------------------------
# Sidecar
# --------------------------------------------------------------------------


class TestLoopSidecar:
    def test_a_legacy_sidecar_is_unchanged(self) -> None:
        legacy = {"paths": [spec.to_dict() for spec in _full_paths()], "cases": []}
        sidecar = parse_current_path_sidecar(legacy)
        assert sidecar.loops == []
        assert len(sidecar.specs) == 5
        assert "loops" not in dump_current_path_specs(sidecar.specs)
        assert parse_current_path_sidecar([spec.to_dict() for spec in _full_paths()]).loops == []

    def test_a_loop_round_trips_through_the_sidecar(self) -> None:
        loop = _loop(conductor=_harness())
        payload = dump_current_path_specs(_full_paths(), loops=[loop])
        assert list(payload) == ["paths", "loops"]
        (parsed,) = parse_current_path_sidecar(payload).loops
        assert parsed == loop
        assert payload["loops"][0]["return"][1] == {"conductor": "NEUTRAL_HARNESS"}
        assert payload["loops"][0]["conductors"][0]["from"] == {"ref": "J2", "pad": "4"}

    @pytest.mark.parametrize(
        ("record", "fragment"),
        [
            ({"name": "L", "continuous_a": 1.0, "forward": [], "bogus": 1}, "unsupported key"),
            (
                {"name": "L", "continuous_a": 1.0, "forward": [{"path": "P"}]},
                "'direction' must be one of forward, reverse",
            ),
            (
                {"name": "L", "continuous_a": 1.0, "forward": [{"path": "P", "conductor": "C"}]},
                "exactly one of 'path' or 'conductor'",
            ),
            (
                {
                    "name": "L",
                    "continuous_a": 1.0,
                    "forward": [{"conductor": "C", "direction": "forward"}],
                },
                "takes no 'direction'",
            ),
            (
                {
                    "name": "L",
                    "continuous_a": 1.0,
                    "forward": [{"conductor": "C"}],
                    "conductors": [{"name": "C", "from": {"ref": "A", "pad": "1"}}],
                },
                "missing 'to' endpoint",
            ),
            (
                {
                    "name": "L",
                    "continuous_a": 1.0,
                    "forward": [{"conductor": "C"}],
                    "conductors": [
                        {
                            "name": "C",
                            "from": {"ref": "A", "pad": "1"},
                            "to": {"ref": "A", "pad": "1"},
                        }
                    ],
                },
                "same pad",
            ),
            (
                {
                    "name": "L",
                    "continuous_a": 1.0,
                    "forward": [],
                    "division": {"at": {"ref": "J", "pad": "1"}},
                },
                "non-empty 'branches'",
            ),
            ({"name": "L", "continuous_a": 1.0, "forward": [], "return": "x"}, "must be a list"),
            ({"name": "L", "continuous_a": 0.0, "forward": []}, "'continuous_a' must be positive"),
            (
                {"name": "L", "continuous_a": 1.0, "duty_cycle": 0.2, "forward": []},
                "'duty_cycle' declared without 'pulsed_a'",
            ),
            (
                {"name": "L", "continuous_a": 1.0, "pulsed_a": 0.5, "forward": []},
                "is below 'continuous_a'",
            ),
        ],
    )
    def test_a_malformed_record_is_rejected_not_ignored(self, record, fragment) -> None:
        # The reader that ignored the reporter's loop records is the defect.
        with pytest.raises(ValueError, match=fragment):
            parse_current_path_sidecar({"paths": [], "loops": [record]})

    def test_duplicate_loop_and_conductor_names_are_rejected(self) -> None:
        loop = {"name": "L", "continuous_a": 1.0, "forward": []}
        with pytest.raises(ValueError, match="operating loop 'L' more than once"):
            parse_current_path_sidecar({"paths": [], "loops": [loop, dict(loop)]})
        twin = {"name": "C", "from": {"ref": "A", "pad": "1"}, "to": {"ref": "B", "pad": "1"}}
        with pytest.raises(ValueError, match="declares conductor 'C' twice"):
            parse_current_path_sidecar(
                {"paths": [], "loops": [{**loop, "conductors": [twin, dict(twin)]}]}
            )

    def test_loop_thermal_current_matches_a_path_declaring_the_same_waveform(self) -> None:
        assert (
            _loop().thermal_design_current()
            == _ret_out(**_waveform(BASE_A, PEAK_A, DUTY)).thermal_design_current()
        )
        assert _loop().thermal_design_current().current_a == pytest.approx(RMS_A)


# --------------------------------------------------------------------------
# The two-span return and a named bridge, against the manual control
# --------------------------------------------------------------------------


class TestSoundLoop:
    def test_both_return_spans_are_judged_at_the_loop_rms_like_the_control(self) -> None:
        """The per-section measurements equal what assigning the waveform by hand gives."""
        pcb = _controller_pcb()
        _, control = _check(pcb, _full_paths())
        rule, looped = _check(pcb, _full_paths(), [_loop(conductor=_harness())])

        control_errors = sorted(_width_errors(control), key=lambda e: e.location)
        looped_errors = sorted(_width_errors(looped), key=lambda e: e.location)
        assert len(control_errors) == 2
        assert [(e.location, e.required_value, e.actual_value) for e in looped_errors] == [
            (e.location, e.required_value, e.actual_value) for e in control_errors
        ]
        # Both physical return spans, each at 24.2365 A RMS, on its own net.
        assert {e.items[0] for e in looped_errors} == {"RET_OUT", "RET_MAIN"}
        for error in looped_errors:
            assert f"{RMS_A:.4g}A RMS" in error.message
            assert error.required_value == pytest.approx(12.197, abs=1e-3)
        assert {e.layer for e in looped_errors} == {"F.Cu"}

        # The loop itself adds no error: the chain is continuous through the
        # declared bridge across the two board nets, and the bridge is rated.
        assert _loop_findings(looped, "errors") == []
        assert _loop_findings(looped, "warnings") == []
        (notice,) = _loop_findings(looped, "infos")
        assert (
            f"carries {RMS_A:.4g}A RMS (45A peak at 20% duty over 15.1A continuous)"
            in notice.message
        )
        assert "forward OUTLET_LINE (J1.1 -> J2.1)" in notice.message
        assert "RET_OUT (J2.2 -> J2.4)" in notice.message
        assert "NEUTRAL_HARNESS (J2.4 -> J1.4, external)" in notice.message
        assert "RET_MAIN (J1.4 -> J1.2)" in notice.message
        assert (
            "the return divides at J1.2 into GEN_NEUTRAL (J1.2 -> J1.3, forward)" in notice.message
        )
        assert "STORE_NEUTRAL (J1.5 -> J1.2, reverse)" in notice.message

        records = [r for r in rule.screenings if "loop" in r]
        by_path = {r["path"]: r for r in records}
        assert set(by_path) == {"OUTLET_LINE", "RET_OUT", "RET_MAIN"}
        assert by_path["RET_OUT"]["entry"] == "J2.2" and by_path["RET_OUT"]["exit"] == "J2.4"
        assert by_path["RET_MAIN"]["entry"] == "J1.4" and by_path["RET_MAIN"]["exit"] == "J1.2"
        assert by_path["RET_OUT"]["loop_current_a"] == pytest.approx(RMS_A)
        assert by_path["RET_OUT"]["loop_basis"] == "rms"
        assert by_path["RET_OUT"]["pulsed_a"] == PEAK_A and by_path["RET_OUT"]["duty_cycle"] == DUTY
        assert by_path["OUTLET_LINE"]["status"] == "pass"
        assert by_path["RET_OUT"]["status"] == "nominal_shortfall"

    def test_a_continuous_loop_is_judged_at_its_continuous_current(self) -> None:
        pcb = _controller_pcb()
        specs = [
            _outlet_line(continuous_a=10.0),
            _ret_out(continuous_a=10.0),
            _ret_main(continuous_a=10.0),
            _gen_neutral(10.0),
            _store_neutral(pulsed_a=0.01),
        ]
        _, results = _check(
            pcb,
            specs,
            [
                _loop(
                    conductor=_harness(),
                    continuous_a=10.0,
                    pulsed_a=None,
                    duty_cycle=None,
                    pulse_duration_s=None,
                )
            ],
        )
        assert results.errors == []
        (notice,) = _loop_findings(results, "infos")
        assert "carries 10A continuous" in notice.message

    def test_a_pulse_without_duration_says_fusing_was_not_checked(self) -> None:
        _, results = _check(
            _controller_pcb(), _full_paths(), [_loop(conductor=_harness(), pulse_duration_s=None)]
        )
        (warning,) = _loop_findings(results, "warnings")
        assert "fusing was not checked" in warning.message

    def test_the_loops_pulse_is_checked_for_fusing_where_the_path_declares_none(self) -> None:
        # A 12 s, 45 A event fuses 7.0 mm of 2 oz copper (limit ~40.8 A); a
        # path declared continuous alone never runs the fusing check.
        assert (
            adiabatic_fusing_current(RETURN_WIDTH_MM, copper_weight_oz=2.0, duration_s=12.0)
            < PEAK_A
        )
        specs = [
            _outlet_line(continuous_a=BASE_A),
            _ret_out(continuous_a=BASE_A),
            _ret_main(continuous_a=BASE_A),
            _gen_neutral(),
            _store_neutral(pulsed_a=0.01),
        ]
        _, results = _check(
            _controller_pcb(),
            specs,
            [_loop(conductor=_harness(), pulse_duration_s=12.0)],
        )
        fusing = [e for e in results.errors if "the loop's 45A pulse for 12s" in e.message]
        assert {e.items[1] for e in fusing} == {"RET_OUT", "RET_MAIN"}
        assert all(e.required_value == pytest.approx(40.84, abs=0.01) for e in fusing)

    def test_a_loop_fusing_failure_is_folded_into_the_section_record(self) -> None:
        specs = [
            _outlet_line(continuous_a=BASE_A),
            _ret_out(continuous_a=BASE_A),
            _ret_main(continuous_a=BASE_A),
            _gen_neutral(),
            _store_neutral(pulsed_a=0.01),
        ]
        rule, _ = _check(
            _controller_pcb(),
            specs,
            [_loop(conductor=_harness(), pulse_duration_s=12.0)],
        )
        records = {r["path"]: r for r in rule.screenings if "loop" in r}
        for name in ("RET_OUT", "RET_MAIN"):
            assert records[name]["status"] != "pass"
            assert records[name]["pulse_fusing"]["status"] == "pulse_fusing_failure"
            (finding,) = records[name]["pulse_fusing"]["findings"]
            assert finding
            assert "duplicate_of_path" not in finding

    def test_a_fusing_pulse_the_path_already_declared_is_recorded_not_re_reported(self) -> None:
        """Issue #11329: the record measures always; only the error is reported once."""
        pcb = _controller_pcb()
        specs = _matched_pulse_specs()
        _, control = _check(pcb, specs)
        rule, looped = _check(pcb, specs, [_loop(conductor=_harness(), **MATCHED_PULSE)])

        # One failure is one error: nothing is added beside the two per-path
        # fusing errors (the third is the division's declaration mismatch).
        assert len(control.errors) == 2
        assert len(looped.errors) == 3
        assert not [e for e in looped.errors if "the loop's 45A pulse" in e.message]

        records = {r["path"]: r for r in rule.screenings if "loop" in r}
        for name in ("RET_OUT", "RET_MAIN"):
            assert records[name]["status"] == "pulse_fusing_failure"
            pulse = records[name]["pulse_fusing"]
            assert pulse["status"] == "pulse_fusing_failure"
            (finding,) = pulse["findings"]
            assert finding["duplicate_of_path"] is True
            assert finding["layer"] == "F.Cu" and finding["status"] == "fuse"
            assert finding["evaluated_a"] == PEAK_A
            assert finding["fusing_limit_a"] == pytest.approx(40.84, abs=0.01)
        # A section the loop's pulse does not fuse still reads pass.
        line = records["OUTLET_LINE"]
        assert line["status"] == "pass"
        assert line["pulse_fusing"]["status"] == "pass"
        assert line["pulse_fusing"]["findings"] == []

    @pytest.mark.parametrize(
        "path_peak, already_reported",
        [
            (50.0, True),  # the path declared the more stressful pulse
            (42.0, False),  # the loop's is the more stressful one
        ],
    )
    def test_only_the_more_stressful_pulse_declaration_is_reported(
        self, path_peak: float, already_reported: bool
    ) -> None:
        """Both declarations fuse the span; the weaker one is the duplicate."""
        section = {**MATCHED_PULSE, "pulsed_a": path_peak}
        rule, results = _check(
            _controller_pcb(),
            _matched_pulse_specs(ret_out=section, ret_main=section),
            [_loop(conductor=_harness(), **MATCHED_PULSE)],
        )

        reported = [e for e in results.errors if "the loop's 45A pulse" in e.message]
        assert len(reported) == (0 if already_reported else 2)
        records = {r["path"]: r for r in rule.screenings if "loop" in r}
        for name in ("RET_OUT", "RET_MAIN"):
            assert records[name]["pulse_fusing"]["status"] == "pulse_fusing_failure"
            (finding,) = records[name]["pulse_fusing"]["findings"]
            assert finding["evaluated_a"] == PEAK_A
            assert ("duplicate_of_path" in finding) is already_reported

    def test_verbose_stanza_prints_loop_records(self, capsys) -> None:
        from kicad_tools.cli.check_cmd import print_path_ampacity_screenings_stanza

        rule, _ = _check(_controller_pcb(), _full_paths(), [_loop(conductor=_harness())])
        records = [r for r in rule.screenings if "loop" in r]
        assert records
        assert all("thermal_current_a" in r for r in records)
        print_path_ampacity_screenings_stanza(rule.screenings)
        out = capsys.readouterr().out
        assert "Path ampacity finished-width screening:" in out
        assert "'RET_OUT'" in out

    def test_verbose_stanza_prints_a_loop_fusing_record(self, capsys) -> None:
        from kicad_tools.cli.check_cmd import print_path_ampacity_screenings_stanza

        specs = [
            _outlet_line(continuous_a=BASE_A),
            _ret_out(continuous_a=BASE_A),
            _ret_main(continuous_a=BASE_A),
            _gen_neutral(),
            _store_neutral(pulsed_a=0.01),
        ]
        rule, _ = _check(
            _controller_pcb(), specs, [_loop(conductor=_harness(), pulse_duration_s=12.0)]
        )
        print_path_ampacity_screenings_stanza(rule.screenings)
        out = capsys.readouterr().out
        assert "Pulse fusing (45A for 12s): pulse_fusing_failure" in out
        assert "already reported" not in out

    def test_verbose_stanza_marks_a_loop_finding_the_path_already_reported(self, capsys) -> None:
        from kicad_tools.cli.check_cmd import print_path_ampacity_screenings_stanza

        rule, _ = _check(
            _controller_pcb(),
            _matched_pulse_specs(),
            [_loop(conductor=_harness(), **MATCHED_PULSE)],
        )
        print_path_ampacity_screenings_stanza(rule.screenings)
        fuse_lines = [
            line for line in capsys.readouterr().out.splitlines() if "40.84A limit -> fuse" in line
        ]
        # The per-path findings stand alone; the loop's carry the marker.
        assert len(fuse_lines) == 4
        assert sum(line.endswith("-> fuse") for line in fuse_lines) == 2
        assert any(
            line.endswith(
                "whole pulse 45A against 40.84A limit -> fuse (already reported by path 'RET_OUT')"
            )
            for line in fuse_lines
        )
        assert any(
            line.endswith(
                "whole pulse 45A against 40.84A limit -> fuse (already reported by path 'RET_MAIN')"
            )
            for line in fuse_lines
        )


# --------------------------------------------------------------------------
# Distinct, actionable results
# --------------------------------------------------------------------------


class TestChainBreaks:
    def test_missing_bridge_is_a_missing_span_and_the_copper_is_still_judged(self) -> None:
        loop = _loop(
            return_sections=(
                LoopSection(path="RET_OUT", direction="forward"),
                LoopSection(path="RET_MAIN", direction="forward"),
            ),
            conductor=_harness(),
        )
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        (missing,) = _loop_findings(results, "errors")
        assert (
            "nothing connects J2.4 (the end of return section 1 RET_OUT) to J1.4" in missing.message
        )
        assert (
            "declare the external conductor between them, or the copper is missing"
            in missing.message
        )
        assert set(missing.items) == {"OUTLET", "RET_OUT", "RET_MAIN"}
        (unused,) = _loop_findings(results, "warnings")
        assert (
            "'NEUTRAL_HARNESS' is declared but no forward or return section crosses it"
            in unused.message
        )
        # The evaluable spans keep their findings.
        assert len(_width_errors(results)) == 2

    def test_an_undeclared_conductor_is_named(self) -> None:
        _, results = _check(_controller_pcb(), _full_paths(), [_loop()])
        (error,) = _loop_findings(results, "errors")
        assert (
            "names external conductor 'NEUTRAL_HARNESS', which the loop does not declare"
            in error.message
        )

    def test_reversed_bridge_is_reported_as_declared_backwards(self) -> None:
        _, results = _check(
            _controller_pcb(), _full_paths(), [_loop(conductor=_harness("J1.4", "J2.4"))]
        )
        (error,) = _loop_findings(results, "errors")
        assert (
            "external conductor 'NEUTRAL_HARNESS' is declared from J1.4 to J2.4, but the loop "
            "reaches J2.4 first (at the end of return section 1 RET_OUT); reverse its 'from'/'to'"
            in error.message
        )
        # One break, one finding: nothing further is claimed about the chain.
        assert _loop_findings(results, "infos") == []

    def test_wrong_conductor_endpoint_is_an_endpoint_error_not_a_polarity_one(self) -> None:
        _, results = _check(
            _controller_pcb(), _full_paths(), [_loop(conductor=_harness("J2.4", "J1.3"))]
        )
        (error,) = _loop_findings(results, "errors")
        assert (
            "'NEUTRAL_HARNESS' ends at J1.3, but return section 3 RET_MAIN is entered at J1.4"
            in error.message
        )
        assert "declare 'forward'" not in error.message

    @pytest.mark.parametrize(
        ("section", "fragment"),
        [
            (LoopSection(path="RET_MAIN", direction="reverse"), "RET_MAIN"),
            (LoopSection(path="RET_OUT", direction="reverse"), "RET_OUT"),
        ],
    )
    def test_a_reversed_section_is_a_polarity_error_with_its_fix(self, section, fragment) -> None:
        sections = [_s for _s in _loop().return_sections if _s.path != section.path]
        order = (
            (section, *sections)
            if section.path == "RET_OUT"
            else (sections[0], sections[1], section)
        )
        _, results = _check(
            _controller_pcb(), _full_paths(), [_loop(return_sections=order, conductor=_harness())]
        )
        errors = _loop_findings(results, "errors")
        polarity = [
            e
            for e in errors
            if "is declared 'reverse'" in e.message and "declare 'forward'" in e.message
        ]
        assert len(polarity) == 1
        assert fragment in polarity[0].message
        assert "nothing connects" not in polarity[0].message

    def test_an_incomplete_return_does_not_reach_the_division(self) -> None:
        loop = _loop(
            return_sections=(
                LoopSection(path="RET_OUT", direction="forward"),
                LoopSection(conductor="NEUTRAL_HARNESS"),
            ),
            conductor=_harness(),
        )
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        errors = _loop_findings(results, "errors")
        assert any(
            "the return divides at J1.2, but the return chain ends at J1.4 (the end of return section 2 "
            "NEUTRAL_HARNESS)" in e.message
            for e in errors
        )
        assert len(_width_errors(results)) == 2

    def test_no_return_section_is_flagged(self) -> None:
        loop = _loop(return_sections=(), conductor=_harness())
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        (error,) = _loop_findings(results, "errors")
        assert "it declares no return section" in error.message

    def test_an_unresolved_return_span_keeps_the_per_path_finding(self) -> None:
        pcb = _controller_pcb()
        pcb.segments.pop(2)  # RET_MAIN loses its copper
        _, results = _check(pcb, _full_paths(), [_loop(conductor=_harness())])
        assert any("'RET_MAIN'" in e.message and "unresolved" in e.message for e in results.errors)
        loop_errors = _loop_findings(results, "errors")
        assert any(
            "path 'RET_MAIN' is unresolved, so the loop cannot be followed" in e.message
            for e in loop_errors
        )
        # RET_OUT and the forward line were evaluable and still judged.
        assert {e.items[0] for e in _width_errors(results)} == {"RET_OUT"}

    def test_a_division_at_the_wrong_pad_names_where_the_return_ends(self) -> None:
        loop = _loop(conductor=_harness())
        loop = dataclasses.replace(
            loop,
            division=LoopDivision(
                at=PathEndpoint("J1", "4"), branches=("GEN_NEUTRAL", "STORE_NEUTRAL")
            ),
        )
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        errors = _loop_findings(results, "errors")
        assert any(
            "the return divides at J1.4, but the return chain ends at J1.2 (the end of return section 3 RET_MAIN)"
            in e.message
            for e in errors
        )
        assert sum("does not attach to the division at J1.4" in e.message for e in errors) == 2
        assert _loop_findings(results, "infos") == []

    def test_a_reversed_last_section_is_reported_once_by_the_walk(self) -> None:
        # The walk names the polarity; the division's mismatch is a
        # consequence of that break and is not repeated.
        loop = _loop(
            return_sections=(
                LoopSection(path="RET_OUT", direction="forward"),
                LoopSection(conductor="NEUTRAL_HARNESS"),
                LoopSection(path="RET_MAIN", direction="reverse"),
            ),
            conductor=_harness(),
        )
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        errors = _loop_findings(results, "errors")
        assert len(errors) == 1
        assert "is declared 'reverse' but the loop reaches its source J1.4" in errors[0].message

    def test_forward_and_return_must_not_meet_at_one_pad(self) -> None:
        loop = _loop(
            forward=(LoopSection(path="RET_OUT", direction="forward"),),
            return_sections=(LoopSection(path="RET_OUT", direction="reverse"),),
            conductor=_harness(),
            division=None,
        )
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        errors = _loop_findings(results, "errors")
        assert any("meet at J2.4; the load must sit between them" in e.message for e in errors)
        assert any("is listed in more than one section" in e.message for e in errors)

    @pytest.mark.parametrize("chain", ["forward", "return"])
    def test_an_unknown_path_name_breaks_the_loop_without_a_sound_notice(self, chain) -> None:
        """An unresolved section makes the loop unsound: no "every section judged" info,
        and no consequential division error about where the broken chain ends."""
        typo = LoopSection(path="NOPE", direction="forward")
        if chain == "forward":
            loop = _loop(forward=(typo,), conductor=_harness())
        else:
            loop = _loop(
                return_sections=(
                    LoopSection(path="RET_OUT", direction="forward"),
                    LoopSection(conductor="NEUTRAL_HARNESS"),
                    typo,
                ),
                conductor=_harness(),
            )
        _, results = _check(_controller_pcb(), _full_paths(), [loop])
        (error,) = _loop_findings(results, "errors")
        assert "names unknown path 'NOPE'" in error.message
        assert _loop_findings(results, "infos") == []

    def test_an_ambiguous_path_name_breaks_the_loop_without_a_sound_notice(self) -> None:
        specs = [*_full_paths(), _outlet_line(**_waveform(BASE_A, PEAK_A, DUTY))]
        _, results = _check(_controller_pcb(), specs, [_loop(conductor=_harness())])
        errors = _loop_findings(results, "errors")
        assert any("is ambiguous" in e.message for e in errors)
        assert not any("the return chain ends at" in e.message for e in errors)
        assert _loop_findings(results, "infos") == []

    def test_malformed_numbers_name_the_record_kind(self) -> None:
        with pytest.raises(ValueError, match=r"operating loop 'L1' has non-numeric 'pulsed_a'"):
            OperatingLoop.from_dict({"name": "L1", "continuous_a": 1, "pulsed_a": "big"})
        with pytest.raises(ValueError, match=r"external conductor 'W' has non-numeric 'rating_a'"):
            ExternalConductor.from_dict(
                {
                    "name": "W",
                    "from": {"ref": "J1", "pad": "1"},
                    "to": {"ref": "J2", "pad": "1"},
                    "rating_a": "sixty",
                }
            )


class TestDeclarationConflicts:
    def test_an_understated_return_that_passes_alone_fails_under_the_loop(self) -> None:
        """The issue's reproduction: both returns at 15 A pass with no loop."""
        pcb = _controller_pcb()
        understated = [
            _outlet_line(**_waveform(BASE_A, PEAK_A, DUTY)),
            _ret_out(continuous_a=15.0),
            _ret_main(continuous_a=15.0),
            _gen_neutral(),
            _store_neutral(),
        ]
        _, alone = _check(pcb, understated)
        assert alone.errors == [] and alone.warnings == []

        rule, looped = _check(pcb, understated, [_loop(conductor=_harness())])
        width = sorted(_width_errors(looped), key=lambda e: e.location)
        assert len(width) == 2
        assert {e.items[:2] for e in width} == {("OUTLET", "RET_OUT"), ("OUTLET", "RET_MAIN")}
        assert all(f"too narrow for {RMS_A:.4g}A RMS" in e.message for e in width)
        assert all(e.required_value == pytest.approx(12.197, abs=1e-3) for e in width)
        assert "return section 1 RET_OUT (J2.2 -> J2.4)" in width[0].message + width[1].message
        assert "return section 3 RET_MAIN (J1.4 -> J1.2)" in width[0].message + width[1].message

        understated_errors = [
            e for e in _loop_findings(looped, "errors") if "is declared for" in e.message
        ]
        assert len(understated_errors) == 2
        assert {e.items[1] for e in understated_errors} == {"RET_OUT", "RET_MAIN"}
        for error in understated_errors:
            assert (
                "carries 24.24A RMS (45A peak at 20% duty over 15.1A continuous)" in error.message
            )
            assert "is declared for 15A continuous" in error.message
            assert error.actual_value == 15.0 and error.required_value == pytest.approx(RMS_A)
        records = {r["path"]: r for r in rule.screenings if "loop" in r}
        assert records["RET_OUT"]["loop_current_a"] == pytest.approx(RMS_A)

    def test_a_conflicting_duty_is_its_own_finding(self) -> None:
        # 45 A at 30 % duty is 27.7 A RMS, above the loop: not understated,
        # but still a different description of the same pulse.
        _, results = _check(
            _controller_pcb(),
            _full_paths(ret_out=_waveform(BASE_A, PEAK_A, 0.3)),
            [_loop(conductor=_harness())],
        )
        (conflict,) = [e for e in _loop_findings(results, "errors") if "duty" in e.message]
        assert "pulsed at duty_cycle 0.2, but path 'RET_OUT' declares 0.3" in conflict.message
        assert conflict.actual_value == 0.3 and conflict.required_value == DUTY
        assert not any("is declared for" in e.message for e in _loop_findings(results, "errors"))

    def test_a_division_whose_branches_do_not_account_for_the_loop_is_flagged(self) -> None:
        specs = _full_paths()
        specs[3] = _gen_neutral(10.0)
        _, results = _check(_controller_pcb(), specs, [_loop(conductor=_harness())])
        errors = _loop_findings(results, "errors")
        (continuous,) = [
            e
            for e in errors
            if "declare 10.01A continuous in total, but the loop carries 15.1A" in e.message
        ]
        assert set(continuous.items) == {"OUTLET", "GEN_NEUTRAL", "STORE_NEUTRAL"}
        (peak,) = [
            e
            for e in errors
            if "39.9A at the pulse peak in total, but the loop carries 45A" in e.message
        ]
        assert peak.actual_value == pytest.approx(39.9)

    def test_a_branch_that_does_not_attach_to_the_division_is_named(self) -> None:
        specs = _full_paths()
        specs[4] = _path(
            "STORE_NEUTRAL",
            "/RETMAIN",
            "J1.5",
            "J1.3",
            continuous_a=0.01,
            pulsed_a=29.9,
            duty_cycle=DUTY,
        )
        _, results = _check(_controller_pcb(), specs, [_loop(conductor=_harness())])
        errors = _loop_findings(results, "errors")
        assert any(
            "division branch 'STORE_NEUTRAL' (J1.5 -> J1.3) does not attach to the division at J1.2"
            in e.message
            for e in errors
        )
        assert not any("in total, but the loop carries" in e.message for e in errors)


class TestConductorQualification:
    def test_an_unrated_conductor_is_unqualified(self) -> None:
        _, results = _check(
            _controller_pcb(), _full_paths(), [_loop(conductor=_harness(rating_a=None))]
        )
        (warning,) = _loop_findings(results, "warnings")
        assert "'NEUTRAL_HARNESS' (J2.4 -> J1.4) is unqualified" in warning.message
        assert f"not checked for {RMS_A:.4g}A RMS" in warning.message
        assert _loop_findings(results, "errors") == []

    def test_a_conductor_below_the_loop_current_is_an_error(self) -> None:
        _, results = _check(
            _controller_pcb(), _full_paths(), [_loop(conductor=_harness(rating_a=20.0))]
        )
        (error,) = _loop_findings(results, "errors")
        assert (
            "'NEUTRAL_HARNESS' (J2.4 -> J1.4) is rated 20A, below the 24.24A RMS" in error.message
        )
        assert error.actual_value == pytest.approx(RMS_A) and error.required_value == 20.0


# --------------------------------------------------------------------------
# The published schema example (docs/reference/cli.md) stays honest
# --------------------------------------------------------------------------

LOOPS_HEADING = "##### Operating loops: a return through off-board conductors (`loops`)"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _published_loop_sidecar() -> dict:
    text = (REPO_ROOT / "docs" / "reference" / "cli.md").read_text()
    start = text.index(LOOPS_HEADING)
    section = text[start : text.index("\n##### ", start + 1)]
    block = section.index("```json\n")
    return json.loads(section[block + len("```json\n") : section.index("\n```", block)])


class TestPublishedExample:
    def test_the_docs_example_parses_and_finds_the_understated_return(self) -> None:
        """The published example is the issue's reproduction, end to end."""
        sidecar = parse_current_path_sidecar(_published_loop_sidecar())
        (loop,) = sidecar.loops
        assert loop.name == "OUTLET" and len(loop.return_sections) == 3
        assert loop.conductors[0].rating_a == 60.0
        rule = PathAmpacityRule(specs=sidecar.specs, loops=sidecar.loops)
        results = rule.check(_controller_pcb(), _design_rules_2oz())
        understated = [e for e in results.errors if "is declared for 15A continuous" in e.message]
        assert {e.items[1] for e in understated} == {"RET_OUT", "RET_MAIN"}
        width = sorted(_width_errors(results), key=lambda e: e.location)
        assert len(width) == 2
        assert all(f"too narrow for {RMS_A:.4g}A RMS" in e.message for e in width)
        assert _loop_findings(results, "warnings") == []
        # The declarations disagree, so the loop is not described as sound.
        assert _loop_findings(results, "infos") == []

    def test_every_sidecar_key_the_docs_show_is_one_the_reader_defines(self) -> None:
        payload = _published_loop_sidecar()
        assert set(payload) <= {"paths", "cases", "loops", "trace_width_tolerance"}
        (loop,) = payload["loops"]
        assert set(loop) == {
            "name",
            "notes",
            "continuous_a",
            "pulsed_a",
            "duty_cycle",
            "pulse_duration_s",
            "forward",
            "return",
            "division",
            "conductors",
        }
        for section in (*loop["forward"], *loop["return"]):
            assert set(section) <= {"path", "direction", "conductor"}


# --------------------------------------------------------------------------
# Through the CLI: the sidecar's ``loops`` reach the rule from ``kct check``
# --------------------------------------------------------------------------

_PCB_TEMPLATE = """(kicad_pcb
  (version 20240108)
  (generator "test")
  (generator_version "8.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "/OUTLET")
  (net 2 "/RETOUT")
  (net 3 "/RETMAIN")
  (gr_rect (start 0 0) (end 200 120)
    (stroke (width 0.1) (type default))
    (fill none)
    (layer "Edge.Cuts")
  )
  (footprint "TH:Conn"
    (layer "F.Cu")
    (at 20 30)
    (fp_text reference "J1" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "/OUTLET"))
    (pad "2" thru_hole circle (at 0 60) (size 1 1) (drill 0.5) (layers "*.Cu") (net 3 "/RETMAIN"))
    (pad "3" thru_hole circle (at 0 80) (size 1 1) (drill 0.5) (layers "*.Cu") (net 3 "/RETMAIN"))
    (pad "4" thru_hole circle (at 0 30) (size 1 1) (drill 0.5) (layers "*.Cu") (net 3 "/RETMAIN"))
    (pad "5" thru_hole circle (at 40 80) (size 1 1) (drill 0.5) (layers "*.Cu") (net 3 "/RETMAIN"))
  )
  (footprint "TH:Conn"
    (layer "F.Cu")
    (at 180 30)
    (fp_text reference "J2" (at 0 -3) (layer "F.SilkS"))
    (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (net 1 "/OUTLET"))
    (pad "2" thru_hole circle (at 0 60) (size 1 1) (drill 0.5) (layers "*.Cu") (net 2 "/RETOUT"))
    (pad "4" thru_hole circle (at 0 30) (size 1 1) (drill 0.5) (layers "*.Cu") (net 2 "/RETOUT"))
  )
  (segment (start 20 30) (end 180 30) (width {forward}) (layer "F.Cu") (net 1)
    (uuid "00000000-0000-0000-0000-000000000001"))
  (segment (start 180 90) (end 180 60) (width {ret}) (layer "F.Cu") (net 2)
    (uuid "00000000-0000-0000-0000-000000000002"))
  (segment (start 20 60) (end 20 90) (width {ret}) (layer "F.Cu") (net 3)
    (uuid "00000000-0000-0000-0000-000000000003"))
  (segment (start 20 90) (end 20 110) (width {ret}) (layer "F.Cu") (net 3)
    (uuid "00000000-0000-0000-0000-000000000004"))
  (segment (start 60 110) (end 20 90) (width {ret}) (layer "F.Cu") (net 3)
    (uuid "00000000-0000-0000-0000-000000000005"))
)
"""


def _write_board(path: Path) -> Path:
    path.write_text(_PCB_TEMPLATE.format(forward=FORWARD_WIDTH_MM, ret=RETURN_WIDTH_MM))
    return path


def _run_check(pcb: Path, report: Path, sidecar: Path) -> int:
    from kicad_tools.cli.check_cmd import main

    return main(
        [
            str(pcb),
            "--mfr",
            "jlcpcb",
            "--only",
            "path_ampacity",
            "--current-paths",
            str(sidecar),
            "--output",
            str(report),
            "--format",
            "json",
            "--allow-incomplete",
        ]
    )


class TestCli:
    def test_kct_check_reports_the_loop_from_the_sidecar(self, tmp_path: Path) -> None:
        pcb = _write_board(tmp_path / "board.kicad_pcb")
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(
            json.dumps(
                dump_current_path_specs(
                    _full_paths(), loops=[_loop(conductor=_harness("J1.4", "J2.4"))]
                )
            )
        )
        report = tmp_path / "report.json"
        assert _run_check(pcb, report, sidecar) == 2
        violations = [
            v
            for v in json.loads(report.read_text())["violations"]
            if v.get("rule_id") == "path_ampacity"
        ]
        messages = [v["message"] for v in violations]
        assert any(
            "Operating loop 'OUTLET': external conductor 'NEUTRAL_HARNESS' is declared from J1.4 to J2.4"
            in m
            for m in messages
        )
        # The spans that resolved keep their electrical findings.
        assert (
            sum(
                "Current path 'RET_OUT' (J2.2 -> J2.4)" in m and "too narrow" in m for m in messages
            )
            == 1
        )
        # The loop is not sound, so no notice describes it as followed.
        assert not any(
            v.get("severity") == "info" and "Operating loop" in v["message"] for v in violations
        )

    def test_kct_check_reports_an_understated_return_under_a_loop(self, tmp_path: Path) -> None:
        pcb = _write_board(tmp_path / "board.kicad_pcb")
        report = tmp_path / "report.json"
        specs = _full_paths()
        specs[1] = _ret_out(continuous_a=15.0)
        specs[2] = _ret_main(continuous_a=15.0)
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(
            json.dumps(dump_current_path_specs(specs, loops=[_loop(conductor=_harness())]))
        )
        assert _run_check(pcb, report, sidecar) == 2
        violations = [
            v
            for v in json.loads(report.read_text())["violations"]
            if v.get("rule_id") == "path_ampacity"
        ]
        messages = [v["message"] for v in violations]
        assert any(
            "Operating loop 'OUTLET' return section 1 RET_OUT (J2.2 -> J2.4) carries 24.24A RMS"
            in m
            and "is declared for 15A continuous" in m
            for m in messages
        )
        # The declarations disagree, so no notice describes the loop as sound.
        assert not any(
            v.get("severity") == "info" and "Operating loop" in v["message"] for v in violations
        )

    def test_a_sidecar_without_loops_keeps_its_legacy_report(self, tmp_path: Path) -> None:
        pcb = _write_board(tmp_path / "board.kicad_pcb")
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(json.dumps(dump_current_path_specs(_full_paths())))
        report = tmp_path / "report.json"
        _run_check(pcb, report, sidecar)
        violations = [
            v
            for v in json.loads(report.read_text())["violations"]
            if v.get("rule_id") == "path_ampacity"
        ]
        assert not any("Operating loop" in v["message"] for v in violations)

    def test_a_malformed_loop_record_fails_the_explicit_sidecar(self, tmp_path: Path) -> None:
        pcb = _write_board(tmp_path / "board.kicad_pcb")
        sidecar = tmp_path / "current_paths.json"
        sidecar.write_text(
            json.dumps({"paths": [], "loops": [{"name": "L", "continuous_a": 1, "bogus": True}]})
        )
        assert _run_check(pcb, tmp_path / "report.json", sidecar) == 1
