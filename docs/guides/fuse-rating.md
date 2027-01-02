# Fuse interrupting-capacity screening

Screen a user-reviewed JSON fault-current declaration against the ordered fuse's
documented breaking capacity with:

```sh
uv run python -m kicad_tools.analysis.fuse_rating fuse-declaration.json > fuse-report.json
```

Exit codes: `0` means every declared case is within or meets an applicable
documented rating with complete evidence, `1` means at least one comparable
declared fault current exceeds the documented breaking capacity, and `2` means
evidence is incomplete, conditions are non-comparable, or the declaration is
invalid.

This check is strictly opt-in: ordinary `kct check` / DRC on a project without
declarations retains its existing findings and exit behavior. It does not
perform fault simulation, infer isolation from MCU or gate state, calculate
series coordination, scrape component catalogs, or perform hardware
qualification.

Use `FuseDeclaration.model_json_schema()` from `kicad_tools.analysis.fuse_rating`
to obtain the complete input schema. Unknown fields, repeated JSON object keys,
nonfinite numbers, duplicate fuse references or case IDs, and contradictory
AC/DC condition combinations are rejected. Nonzero numeric inputs must have magnitude between
`1e-20` and `1e20` (inclusive).

## Runnable declaration example

The following values are **synthetic regression examples** modeled on an AC
control-supply branch (15 A inlet fuse `F1`, 1 A time-delay branch fuse `F2`,
two modeled AC source-only fault cases of 28 A and 55 A symmetrical RMS against
a 35 A breaking capacity at 250 VAC). Replace `sha256` with the SHA256 digest of
your reviewed schematic file. Each declared `mpn` must match the corresponding
schematic symbol's `MPN` property and the `rating.mpn` field exactly. All
evidence paths resolve relative to the declaration file and must stay inside its
directory.

```json
{
  "schema_version": 1,
  "schematic": {
    "path": "controller.kicad_sch",
    "sha256": "<64 lowercase hex digits>"
  },
  "fuses": [
    {
      "reference": "F2",
      "mpn": "SYNTH-1A-TD-35A",
      "description": "1 A time-delay fuse on AC control power supply branch",
      "topology_notes": [
        "Control-supply AC branch remains connected with all MCU commands cleared."
      ],
      "rating": {
        "mpn": "SYNTH-1A-TD-35A",
        "breaking_capacity_a": 35,
        "current_type": "ac",
        "current_basis": "symmetrical_rms",
        "voltage_v": 250,
        "rated_frequencies_hz": [50, 60],
        "provenance": {
          "source": "Synthetic example datasheet, section 8 (35 A @ 250 VAC)",
          "reviewed_by": "Reviewer name",
          "reviewed_on": "2026-12-02"
        }
      },
      "cases": [
        {
          "case_id": "ac_source_low",
          "description": "Modeled AC source A alone (25-28 A symmetrical RMS)",
          "available_fault_current_a": 28,
          "current_type": "ac",
          "current_basis": "symmetrical_rms",
          "voltage_v": 250,
          "frequency_hz": 60,
          "source_scope": "source_only",
          "assumptions": [
            "25-28 A symmetrical RMS from modeled AC source A alone; evaluated at 28 A"
          ]
        },
        {
          "case_id": "ac_source_high",
          "description": "Modeled AC source B alone (50-55 A symmetrical RMS)",
          "available_fault_current_a": 55,
          "current_type": "ac",
          "current_basis": "symmetrical_rms",
          "voltage_v": 250,
          "frequency_hz": 60,
          "source_scope": "source_only",
          "assumptions": [
            "50-55 A symmetrical RMS from modeled AC source B alone; evaluated at 55 A"
          ]
        }
      ]
    }
  ]
}
```

## Expected output

Each declared source case produces a distinct entry in `rows` preserving:

- `reference` and `mpn` (the fuse reference and ordered part identifier),
- `available_fault_current_a`, `breaking_capacity_a`, and `margin_a` (`null`
  whenever conditions are not comparable),
- `service_conditions` and `rating_conditions` recorded separately,
- `rating_evidence` (the rated part MPN, provenance citation, optional bound
  document hash, and any cited `frequency_applicability` records),
- `source_scope` and `source_only_estimate` (`true` for source-only estimates),
- `status` (`pass`, `fail`, or `incomplete`), `outcome` (`within_rating`,
  `meets_rating`, `insufficient_capacity`, or `incomplete_evidence`), `reason`,
  `failures`, `missing`, and `qualifications`.

For the example above, `ac_source_low` (28 A vs 35 A) evaluates to `pass`
(`within_rating`, `margin_a: 7`, `source_only_estimate: true`) and
`ac_source_high` (55 A vs 35 A) evaluates to `fail` (`insufficient_capacity`,
`margin_a: -20`, `source_only_estimate: true`), giving an overall report status
of `fail` and CLI exit code `1`. With complete and applicable evidence, an
available fault current equal to the breaking capacity (`35 A == 35 A`) reports
`pass` (`meets_rating`).

## Interpreting incomplete evidence and qualifications

A comparison returns `incomplete` (exit code `2`) instead of silently passing
whenever applicability or coverage is not established:

- **Frequency qualification (50 Hz vs 60 Hz):** An AC rating stated only at
  `50 Hz` (`"rated_frequencies_hz": [50]`) against a `60 Hz` service retains
  the 50 Hz qualification in `qualifications` and `missing` and cannot pass
  unless `rating.frequency_applicability` cites valid evidence covering `60 Hz`.
- **AC/DC and basis mismatches:** Comparing a DC service against an AC rating
  (or `peak` against `symmetrical_rms`) sets `comparable: false` and
  `margin_a: null` without inventing a cross-basis rating.
- **Unsupported voltage or severity conditions:** A service voltage higher than
  `rating.voltage_v` (for example, 250 VAC service against a 125 VAC rating), a
  more inductive AC `power_factor` than tested, or a longer DC
  `time_constant_ms` than rated precludes a passing result.
- **Missing rating conditions or part mismatch:** Omitting `breaking_capacity_a`,
  `current_type`, `current_basis`, `voltage_v`, AC `rated_frequencies_hz`, or
  `provenance`, populating `conditions_missing`, or supplying a `rating.mpn`
  that differs from the fuse's ordered `mpn` (or from the schematic symbol's
  `MPN`) precludes a passing result.
- **Unaccounted source contributions:** Listing items in
  `unaccounted_contributions` (or setting `source_scope: "partial"`) keeps the
  missing contributions visible and precludes a pass even when the known
  contribution is below the rating. When a known comparable contribution already
  exceeds the rating (such as 55 A > 35 A), the row reports `fail`
  (`insufficient_capacity`) alongside the missing contributions.
- **Upstream protection and series coordination:** Declaring an upstream fuse
  (such as a 15 A inlet fuse `F1`) never lowers or caps
  `available_fault_current_a` (`fault_current_limit_supplied` is always `null`).
  When `relies_on_upstream` is `true` without `series_coordination` evidence,
  missing series-coordination evidence is reported; if the branch fuse already
  exceeds its rating, the exceedance is reported alongside the missing
  coordination evidence.
