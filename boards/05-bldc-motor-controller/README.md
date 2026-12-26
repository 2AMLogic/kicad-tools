# Sensored BLDC Controller

Revision B is a real 42-component, 70 × 90 mm, four-layer small-motor controller:
ATmega328P-AU, DRV8313PWPR integrated triple half bridge, and TPS7A1650DGNR
5 V supply. It includes reverse-input protection, fuse, transient clamp,
charge-pump capacitors, current comparator, Hall inputs, AVR ISP, RUN switch
input, speed trimmer and working commutation firmware.

Start at 12 V with a 0.5 A current-limited bench supply, an unloaded motor,
RUN open and the speed input at its measured low-voltage end. The initial
phase-current target is 0.5 A; the nominal comparator trip is 1 A and firmware
caps duty at 25%. Physical motor operation and thermal performance have not
yet been measured. Read [HARDWARE.md](redesign/HARDWARE.md) before assembly,
programming or power-up; it contains all connector pinouts and verified BOM identities.

Assembly export checks stock for all 23 LCSC numbers. On a fresh machine,
`uv run kct parts sync-catalog` downloads the parts catalog. If preflight
reports a missing part, look up its LCSC number. For example,
`uv run kct parts lookup --no-cache C3167176` refreshes the stock record for fuse F1.

Generate the circuit and reviewed route, run native and manufacturer checks,
and export the assembly bundle with the board recipe.

```sh
uv run python boards/05-bldc-motor-controller/design.py [output-directory]
```

Failed reconstruction leaves the preceding output intact. The route is explicit
reviewed copper in `redesign/routing.json`, guarded by a hash of the actual
component/pad/placement/net geometry. It combines automatic routing with manual
physical corrections; changing circuit geometry requires a new route and fresh
gates. No synthetic routing pads are present in the generated board.

## 3D models in the editable project

`kicad_project.zip` ships no 3D bodies (Issue #11919). By default `kct export`
copies every 3D body that resolves on the exporting host under `3dmodels/` and
rewrites the packaged board's refs to `${KIPRJMOD}/3dmodels/` (#7688), so the
package depended on incidental host libraries: with the pinned cache synced
(`uv run kct models sync`) or a stock KiCad 3D library installed, 16 refs were
rewritten and the recipe exited 1 in `complete_editable_project` with
`Board 05 project archive differs from the checked source
bldc_controller.kicad_pcb`. The recipe now exports with
`--no-project-models`, so the archived board is the checked routed PCB byte
for byte -- the bytes the native DRC, LVS and `kct check` reports are bound
to -- on any host. `complete_editable_project` in `redesign/package.py` holds
that policy: it refuses a `3dmodels/` member and any PCB byte that differs
from the checked board. `manifest.json` lists the 16 stock-library refs under
`models.excluded`; they name KiCad 10's stock 3D library, which the pinned
toolchain renders from its synced subset. Bundling is also ruled out by
`scripts/boards/refresh_readiness.py`, which rebuilds the archive from the
files beside the board and has no source for bundled bodies.

### Reissuing the package

`readiness.json` binds `README.md`, `design.py` and every file under
`output/` as inputs, so a change to any of them needs a re-pin through the
gated refresh. On the pinned toolchain (`KCT_KICAD_DOCKER=1`), reissue the
package from the checked board with the recipe's own packaging step
(`export_package` in `redesign/package.py`: export, drawings, editable
project, manifest, `kct check`, `manufacturing.zip`), then run

```sh
uv run python scripts/boards/refresh_readiness.py boards/05-bldc-motor-controller --checked-at <ISO>
```

which re-runs the native and manufacturer gates, rebuilds the archives and
re-pins `readiness.json`. `design.py` with no output argument rebuilds and
replaces `output/` instead; its fresh bundle has 31 members and carries no
`renders/` or `design-source.zip`. Those belong to the committed manifest
inventory, so once they are back under `output/manufacturing/` rewrite the
outer bundle once with `write_manufacturing_archive(output/manufacturing)`
(`kicad_tools.cli.readiness_cmd`) before the gated refresh. Without that step
the refresh refuses with `manufacturing.zip: archive inventory differs from
the manifest`; with it, the refresh republishes the bundle flat
(`tests/test_refresh_readiness_script.py`).

The active revision-B recipe calls the generic physical power-stitch transaction
before its final native and manufacturing gates. It accepts existing complete
power copper or a safely completed candidate after real refill, preserving all
previous pad bonds and rejecting new native findings. Its retained `readiness/stitch`
ledger contains saved, refilled-before, proposed and refilled-candidate bytes,
native reports and physical pad components. Failed stage evidence is retained in
the `bldc-power-stitch-*` temporary directory named by the error.

Fresh reconstruction at main `7368bf597eaefb2dbe171f79db3c3216843a2ae6` already had
zero native opens/errors and clean copper LVS (149 bound pads); the historical
57-open legacy audit does not describe this active recipe. The generic split-plane
regression in `tests/fixtures/stitch-5388` demonstrates why added vias alone cannot
prove completion. Issue #4410 remains open for its later routing/Kelvin/QFN phases.

The JLCPCB placement file lists all 42 assembly parts, including 36 SMT parts
and the six through-hole parts J1–J5 and RV1. The three board fiducials appear
in the fabrication artwork and are excluded from the placement file.
Solder both driver/regulator exposed pads. Use the included local symbol and
footprint libraries, native drawings, BOM/CPL and firmware. Fresh reconstruction
passed native KiCad DRC/ERC with zero findings and manufacturer checks with
zero errors or warnings. These fabrication checks do not replace motor and
thermal bench validation.

The original DRV8301 circuit is retained in [legacy_drv8301](legacy_drv8301/ARCHIVE.md)
as an electrically invalid historical regression fixture, documented in
[issue #4993](https://github.com/rjwalters/kicad-tools/issues/4993). Its generator
writes `regression-output`; the default command above builds revision B.
