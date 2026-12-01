# Diagnostic discrimination across tolerances

`kicad_tools.analysis.diagnostic_discrimination` answers one question about a
self-test or a protection diagnostic: can a one-dimensional acceptance window
on a measured quantity accept every **healthy** corner across component
tolerances while rejecting a declared **fault**? A shunt reading that is
correctly attributed to the intended copper branch (Issue #11165) can still be
ambiguous. In the bank-return self-test below, a back-to-back MOSFET pair whose
second channel is permanently open conducts through its body diode alone and
reads almost exactly like a healthy pair at every corner of the charge
resistor's tolerance.

The evaluator reads one reviewed policy sidecar and runs nothing. It does not
invoke a simulator, parse waveforms, infer a polarity or an operating point from
a schematic, or synthesize a multi-dimensional classifier. Simulation results
are externally supplied corner values; the operating scope of each decision is
explicitly declared and checked, never inferred.

```sh
uv run python -m kicad_tools.analysis.diagnostic_discrimination policy.json > report.json
```

Exit 1 takes precedence when any assessed decision fails: a healthy corner
leaves its acceptance window, or a declared fault is never rejected. Otherwise
exit 2 means a decision is unassessed or the sidecar is malformed, and exit 0
means every declared decision and fault is assessed and distinguished inside its
declared scope. Every report carries `release_eligible: false`.

## Policy sidecar

The sidecar is a JSON object with `schema_version: 1` and a nonempty
`decisions` array. Duplicate object keys, unknown fields at every level,
booleans used as numbers and non-finite numbers (`NaN`, `Infinity`) are
rejected, so a misspelled field cannot be silently ignored.

| Decision field | Meaning |
|---|---|
| `id` | Name reported with the decision |
| `unit` | Unit of every corner value and window bound in this decision |
| `polarity` | Declared polarity of the measurement, for example `positive` |
| `operating_point` | Nonempty object of condition names to finite numbers or text, for example `{"line_crest_v": 187.0, "store_v": 60.0}` |
| `faults` | Nonempty array of unique target fault ids this decision must reject |
| `steps` | Nonempty array of command steps |
| `measurement`, `branch`, `assumptions` | Optional text metadata; `branch` may name the attributed shunt branch |

| Step field | Meaning |
|---|---|
| `id`, `command_state` | Step name and the commanded state, for example `off` or `on` |
| `polarity`, `operating_point` | The step's own declaration; both must equal the decision's |
| `acceptance_window` | `lower` and `upper` inclusive bounds, in `unit`, with `lower <= upper` |
| `uncertainty` | Nonnegative half-width `±u` of the measurement, in `unit` |
| `healthy` | The healthy observation set |
| `faults` | Object mapping every declared fault id to its observation set |

| Observation field | Meaning |
|---|---|
| `command_state`, `polarity`, `operating_point`, `unit` | The evidence's own declaration; all four must equal the step's and the decision's `unit` |
| `source` | Optional free text recording how the corners were produced |
| `corners` | Nonempty array of `{"corner": "<label>", "value": <finite number>}` with unique labels |

Only `command_state`, `acceptance_window` and `uncertainty` may differ between
the steps of one decision. Every other scope field is repeated on each step and
on each observation set precisely so that a sidecar assembled from runs at
different operating points, polarities, commands or units is detected instead
of quietly combined into a pass.

## Evaluation

For an observation set with corner values `v_i` and a step uncertainty `u`:

- `raw_min` / `raw_max` are the smallest and largest corner values, and
  `min_corner` / `max_corner` name the corners attaining them;
- the measurement interval is `[raw_min - u, raw_max + u]`, reported as
  `meas_min` / `meas_max`. Both the healthy and every fault interval are
  expanded before any comparison, so raw-disjoint ranges whose expanded
  intervals touch or overlap fail.

**Healthy acceptance.** Healthy passes a step when its measurement interval lies
inside the closed acceptance window; a measurement equal to a bound passes.
Any excursion fails the step and the decision, naming the violating healthy
witness corner and the excursion on each side.

**Overlap.** For healthy `H` and a fault `F`, the overlap bounds are
`max(H.min, F.min)` and `min(H.max, F.max)`. When the lower bound is at or
below the upper bound the report gives `overlaps: true`, the
`overlap_interval`, its `overlap_width`, and the healthy and fault corners
attaining each bound. Otherwise it gives `overlaps: false`, the
`separation_margin`, and the closest-approach corners.

**Fault rejection.** A step rejects a fault when the fault's measurement
interval does not touch the acceptance window at all. A fault that touches a
window bound is **not** rejected, because the window is inclusive. When every
step has a valid, compatible scope and healthy passes every window, a fault is
`distinguished` when at least one step rejects it, and the report lists the
distinguishing step ids; otherwise it is `undistinguished` and the decision
fails.

## What is unassessed

A decision is never `passed` on incomplete evidence. It is `unassessed` when a
polarity is missing or blank on the decision, a step or an observation set;
when an `operating_point` is missing or empty; when no fault is declared, a
declared fault has no evidence in some step, or a corner list is empty; or when
a step or an observation set declares a different operating point, polarity,
command state or unit from the one it is used under. Each case names the
offending field. An unassessed fault does not block a failure elsewhere: exit 1
still wins when another decision is `failed`.

A window whose `lower` exceeds its `upper`, a negative `uncertainty`, a
duplicate decision id, a repeated fault id, a repeated corner label, a fault a
step mentions but the decision does not declare, and arithmetic that leaves the
finite range are also `unassessed`.

## Worked case: bank-return self-test

The committed [fixture](../../tests/fixtures/diagnostic_discrimination/bank_return_self_test.json)
reproduces a two-bank ngspice study at a +187 V line crest and a 60 V store,
observing charging current through a 2 mΩ shunt while the 150 Ω charge resistor
is swept over ±5%. The self-test commands the back-to-back MOSFETs `off`, then
`on`.

| Command | Healthy | Second MOSFET channel open |
|---|---|---|
| `off` | 0.000200 A | 0.000200 A |
| `on`, nominal | 0.834848 A | 0.831431 A |
| `on`, resistor −5% | 0.878372 A | 0.874773 A |
| `on`, resistor +5% | 0.795435 A | 0.792183 A |

The `on` step reports a raw overlap of `[0.795435, 0.874773] A`, 0.079338 A
wide, bounded below by the healthy `charge_resistor_+5%` corner and above by
the faulty `charge_resistor_-5%` corner. The `off` step overlaps completely at
0.000200 A. Neither step's acceptance window rejects the fault while accepting
every healthy corner, so the decision is `failed` and the fault
`undistinguished`: no one-dimensional current window at this operating point
and polarity can tell the body-diode-only pair from a healthy one.

The opposite bank is the mirror image. Its shunt sits in the opposite return
leg, so its readings carry the `negative` polarity with the same magnitudes,
and the ambiguity falls on the **first** MOSFET. That decision likewise
reports an overlap of 0.079338 A and fails under its own polarity.

A separate `open_return_lead` fault reads 0.000101 A under the `on` command.
Against the same `on`-command window its closest approach to healthy is
0.795334 A below the minimum healthy corner, so the window rejects it and the
decision is `passed` / `distinguished` with scope metadata naming the
operating point, polarity and command sequence.

Running the fixture gives exit 1 because the two ambiguous decisions fail even
though the open-lead decision passes. A policy holding only the open-lead
decision gives exit 0.

```json
{
  "schema_version": 1,
  "decisions": [
    {
      "id": "bank_a_open_return_lead",
      "unit": "A",
      "polarity": "positive",
      "operating_point": {"line_crest_v": 187.0, "store_v": 60.0, "shunt_ohm": 0.002, "charge_resistor_ohm": 150.0},
      "measurement": "shunt_current_a",
      "branch": "bank_a_return_copper",
      "faults": ["open_return_lead"],
      "steps": [
        {
          "id": "on",
          "command_state": "on",
          "polarity": "positive",
          "operating_point": {"line_crest_v": 187.0, "store_v": 60.0, "shunt_ohm": 0.002, "charge_resistor_ohm": 150.0},
          "acceptance_window": {"lower": 0.79, "upper": 0.88},
          "uncertainty": 0.0,
          "healthy": {
            "command_state": "on", "polarity": "positive", "unit": "A",
            "operating_point": {"line_crest_v": 187.0, "store_v": 60.0, "shunt_ohm": 0.002, "charge_resistor_ohm": 150.0},
            "source": "ngspice two-bank return self-test, on command, 150 Ohm charge resistor swept +/-5%",
            "corners": [
              {"corner": "charge_resistor_-5%", "value": 0.878372},
              {"corner": "charge_resistor_nominal", "value": 0.834848},
              {"corner": "charge_resistor_+5%", "value": 0.795435}
            ]
          },
          "faults": {
            "open_return_lead": {
              "command_state": "on", "polarity": "positive", "unit": "A",
              "operating_point": {"line_crest_v": 187.0, "store_v": 60.0, "shunt_ohm": 0.002, "charge_resistor_ohm": 150.0},
              "source": "ngspice two-bank return self-test, on command, open return lead, nominal charge resistor",
              "corners": [{"corner": "nominal", "value": 0.000101}]
            }
          }
        }
      ]
    }
  ]
}
```

The fixture declares zero measurement uncertainty so that the reported overlap
is the raw corner overlap. A nonzero `uncertainty` only widens both intervals:
it can turn a raw separation into an overlap, and it can push a healthy corner
out of its window, but it can never turn an overlap into a separation.

A `distinguished` verdict is still not release approval. It holds only for the
declared operating point, polarity, command sequence, fault list and supplied
corners; a fault the decision does not declare, a second operating point, or a
multi-dimensional classifier is outside its scope.
