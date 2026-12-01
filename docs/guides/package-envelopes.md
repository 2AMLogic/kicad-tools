# Package envelopes: 3D body vs declared worst case

`kct check` verifies that a footprint *has* a 3D model (`model_coverage`) but
not that the body the model draws matches the part's mechanical envelope. A
stock radial capacitor model can look plausible in the assembly export while
its 16.1 mm can stands in for a part the datasheet permits to be 27 mm tall,
which silently invalidates an enclosure-clearance screen. Native DRC cannot
see this. The `package_envelope` category compares the **placed solid** of each
declared footprint against a worst-case envelope the project declares, and
keeps a nominal model, a missing model and a missing datum visibly distinct
(Issue #11189).

The category is sidecar-gated: a board without
`<board>.package-envelopes.json` next to it reports nothing from it, and a
default `kct check` report is byte-for-byte what it was before.

## The sidecar

`<board>.package-envelopes.json` (for `board.kicad_pcb`, the
`<board>.flat-links.json` convention) declares one record per package:

```json
{
  "version": 1,
  "packages": [
    {
      "label": "ADCR-S03R0SA256MB worst case",
      "lib_id": "Capacitor_Radial:CP_Radial_D10.0mm_P5.00mm",
      "references": ["C1", "C2"],
      "max_body_height_mm": 27.0,
      "max_tail_depth_mm": 3.0,
      "seating_datum_mm": 0.0,
      "approved_model": "models/adcr-s03r0sa256mb_max.step",
      "source": "https://abracon.com/datasheets/ADCR-S03R0S.pdf#page=2"
    }
  ]
}
```

| Key | Meaning |
|-----|---------|
| `label` | Name of the package in findings. Defaults to `packages[i]`. |
| `lib_id` | Match every footprint with this library id. |
| `references` | Match these reference designators. A footprint matches a record by `lib_id` **or** by reference; one of the two is required. |
| `max_body_height_mm` | Datasheet worst-case height of the can or body **above its seating face**. |
| `max_tail_depth_mm` | Worst-case depth of solder tails or leads **past the seating face**, on the opposite side. Optional. |
| `seating_datum_mm` | The Z of the seating face **in the model file's own coordinates**, before the `(model ...)` offset, scale and rotation. |
| `approved_model` | The project-relative STEP the project approved for worst-case fit: a plain relative path or `${KIPRJMOD}/...`. Optional. |
| `source` | Datasheet page or drawing the dimensions come from. Shown in findings. Optional. |

A file that is not JSON, is not version 1, or carries a record with an unknown
key, a non-numeric dimension, an absolute `approved_model` or neither a
`lib_id` nor `references` is reported as `package_envelope_malformed` naming
the record and the key; the well-formed records beside it still run.

## What is measured

**Placed solid geometry, not the file.** The STEP file's solid topology is
followed from its `MANIFOLD_SOLID_BREP` down to the `CARTESIAN_POINT`s the
vertices actually reference, plus the full extent of closed circular edges.
A point the file carries but no solid references -- a construction point, a
placement origin, a B-spline control point -- is never counted. One fixture
model carries an unreferenced point at Z = 99 mm; its 16.1 mm can still reads
16.100 mm, where a scan over every point in the file would call it adequate
for a 27 mm envelope. A body whose extremes lie only on free-form surfaces may
read slightly short, which is the conservative direction for this check. Files
with instanced geometry (`MAPPED_ITEM`) or a length unit other than millimetres
are refused as `package_envelope_model_unreadable` rather than guessed at.

**From an explicit seating datum.** A bounding box alone cannot tell the can
from the leads, so the record declares where the part seats. Body height is
the extent above the datum, tail depth the extent below it, and the two are
reported separately. The datum is placed through the footprint's `(model ...)`
offset, scale and rotation exactly as the exporter places the model (the
convention is verified against `kicad-cli pcb export stl --component-filter`
in the test suite), so a standoff offset of 0.085 mm does not turn a 16.100 mm
can into 16.185 mm. A record that declares neither dimension nor datum yields
`package_envelope_datum_missing`: an unknown, never a pass.

**On both faces.** A back-side footprint mirrors the model through the board,
so the model-local measurement is the same on `F.Cu` and `B.Cu`: the short
can is flagged on either face.

**One finding per package.** Repeated installations are grouped: one finding
lists every affected reference with its face and measured dimension.

## Findings

All `warning` severity, in the advisory bucket with `model_coverage`: `kct
check` still passes without `--strict`.

| Rule | Meaning |
|------|---------|
| `package_envelope_short_body` | The body measures below `max_body_height_mm`. |
| `package_envelope_short_tail` | The tails measure below `max_tail_depth_mm`. |
| `package_envelope_nominal_model` | The model is not the `approved_model`: a stock library model, another project file, or no `approved_model` is declared. |
| `package_envelope_model_missing` | The footprint has no visible model, or a project-relative model file is not there. |
| `package_envelope_model_unreadable` | The model file yields no measurable solid. |
| `package_envelope_datum_missing` | The record declares no seating datum or no dimension to judge. |
| `package_envelope_not_placed` | A declared reference is not on the board. |
| `package_envelope_malformed` | The sidecar could not be read as declared. |

The comparison is one-sided: a body taller than the declared maximum is the
safe direction for a clearance screen and raises nothing.

A model that resolves only through a host library (`${KICAD10_3DMODEL_DIR}`,
`${KCT_LCSC_3D_DIR}`, an absolute path) is `nominal_model` on every host. Its
*measurement* depends on which libraries a host has installed, so it goes to
stderr as a note and never into the report, and the category's coverage reads
`unknown:host_library_refs` -- the same rule `model_coverage` applies to an
absent library (#7743), so committed evidence never differs between a
developer machine and the pinned image.

## Running it

```bash
kct check board.kicad_pcb                         # default set: the category runs when the sidecar exists
kct check board.kicad_pcb --only package_envelope # just this category
kct check board.kicad_pcb --skip package_envelope
```

```
WARN package_envelope_short_body: ADCR-S03R0SA256MB worst case: C1 (F.Cu): body 16.100 mm above the
     seating datum; C3 (B.Cu): body 16.100 mm above the seating datum [model: .../radial_short.step]
     (envelope source: https://abracon.com/datasheets/ADCR-S03R0S.pdf#page=2)
```

To clear it, replace the footprint's model with a project-relative
maximum-envelope STEP (see [Parametric 3D Models](parametric-3d-models.md) for
generating one), declare it as `approved_model`, and re-run.

## Out of scope

Enclosure or MCAD solid import and full 3D collision checks; footprint-plane
(X/Y) extents; generating or fetching models; electrical or thermal claims.
