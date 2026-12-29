# Checking mask-to-copper clearance and exposure

The `mask_to_copper` check (opt-in, except under `--mfr jlcpcb`; see below) compares native solder-mask openings with
individually identified copper objects. It supplements the existing solder-mask
expansion, pad-size and annular-ring checks. See [mask geometry](mask-geometry.md)
for the underlying geometry inspection APIs.

To repair a track that enters its own pad off-centre (the `same-net own-pad
entry` relation), to nudge a disjoint `same-net pass-through` track or via
clear of its own pad's opening, to remove a redundant same-net edge fragment
on its pad, or to widen a pad's own-pour relief past the band the rule
examines, run the `fix-drc` repair pass:
`kct fix-drc board.kicad_pcb --only mask-copper` — see the
[CLI reference](../reference/cli.md#fix-drc). An own-pour relief edits the
pad's thermal gap; the pour re-fills around it on the zone refill that
follows. The pass-through nudge
translates the whole conductor (dragging every same-net end joined to it)
away from the opening until it clears the policy clearance plus a margin;
moves that would crowd other copper, a drill, another opening or pull an end
out of a pad it terminates in are declined with a reason, and every kept move
is re-checked on the saved board. On a partially routed net, the check preserves
each group of pads already joined by copper. `pad_connection_lost` identifies
a refused move that would split a group. By default, a pass-through nudge also
compares KiCad's DRC results before and after the move. A new error or an
increase in unconnected items rejects the candidate, including on boards
without pours. On boards with pours, the command
refills a private copy with the original project rules and checks the saved
copper before publishing the repair.

Supply a process-specific clearance requirement with its source, process and
revision. A manufacturer profile, mask expansion or minimum mask-web width does
not supply this requirement. The example below uses a **fictional test policy**;
replace all four policy values with the requirement for your actual process.

## Default-on under `--mfr` (JLCPCB)

`kct check <board> --mfr jlcpcb` runs `mask_to_copper` with no
`--mask-copper-config`, using an **interim** policy (JLCDFM observation, epic
#8838; to be replaced by the #8839 threshold table): openings closer than
0.09 mm to other copper are errors, those at or below 0.15 mm are warnings that
do not fail the verdict. Mask expansion is the board's native effective
expansion. An explicit `--mask-copper-config` overrides the default policy,
`--skip mask_to_copper` disables it, and runs without `--mfr` (or with a
manufacturer that has no cited policy) stay opt-in. An unqualified KiCad build
leaves the check incomplete and blocks sign-off. The coverage note names the
qualified builds, and says so when the release is admitted but the installed
build of it has not been compared. The verdict is then `incomplete`: exit 2 from
a plain `kct check`, and exit 0 under `--drc-only`, which reports the verdict
but does not gate on it (#11794) — a script that needs the mask check to have
run must read `verdict` (or `summary.coverage_blocking_unknown`), not only the
exit code.
`MaskCopperPolicy.warning_clearance_mm` enables the warning tier in custom
requests too.

## Run through the CLI

Save this request as `mask-request.json`:

```json
{
  "schema": "kct.mask-copper-request.v1",
  "policy": {
    "clearance_mm": 0.1,
    "source": "Fictional test specification, section 3",
    "process": "Example process only",
    "revision": "example-1"
  },
  "intents": [],
  "native": {
    "native_command": ["kicad-cli"],
    "native_python_command": ["/path/to/kicad/python3"],
    "artifact_dir": "mask-review"
  }
}
```

Choose the Python interpreter that can import KiCad's `pcbnew` module. Use the
same qualified build for both `kicad-cli` and `pcbnew`. KiCad 10.0.5, 10.0.6,
10.0.8 and 10.0.9 have each passed the native plot comparison on a build whose
`pcbnew` reports the bare release number. The Ubuntu 24.04 package of 10.0.8,
whose `pcbnew` reports `10.0.8-10.0.8~ubuntu24.04.1` while its `kicad-cli`
prints `10.0.8`, has passed it as its own entry. Qualification is per build:
another packaging of one of those releases leaves the check incomplete until it
has passed the comparison itself. The Ubuntu package of 10.0.9 has not been
compared and is refused.

KiCad 10.0.9 plots some openings differently from earlier releases. On a pad
with a custom padstack, it applies the board's `pad_to_mask_clearance`,
positive or negative, to the mask opening; 10.0.8 and earlier leave that opening
at copper size unless a minimum mask web width is set. The check reads the
geometry of the KiCad build that runs it, so the same board can report different
exposure under 10.0.9 than under an earlier release. With Docker available,
`KCT_KICAD_DOCKER=1` runs both passes in the pinned KiCad image when using the
default commands. `native_command` and
`native_python_command` are argument lists, so container launchers can be used
without shell interpolation. Both processes must see the temporary source files
at the same absolute paths; set `native.scratch_dir` to a shared mounted directory
when needed.

```bash
kct check board.kicad_pcb --only mask_to_copper \
  --mask-copper-config mask-request.json --drc-only \
  --format json --output mask-report.json
```

The config engages the check; an incompatible `--only` or `--skip` selection is
an error. Selecting `--only mask_to_copper` without a policy produces a `not_run`
assessment. An ordinary check without either selection or config does not run
native mask analysis.

Both stdout JSON and the saved report retain `mask_copper_assessments`, including
policy, source binding, coverage reasons, measurements, intent audit and native
geometry provenance. An engaged assessment with violations, numerical uncertainty
or incomplete coverage prevents a pass and returns exit code 2. The
`--allow-incomplete` flag does not waive this assessment. Invalid requests are
command errors.

## Reading the findings

Each `mask_to_copper` finding names both sides of the exposure:

```text
Mask-to-copper overlap: violation; exposed area 0.12 mm²; assessment measurement 7;
opening pad:R1/1; exposed copper segment (net GND); same-net own-pad entry
```

`opening` is `pad:<reference>/<pad number>` when the owning pad is identified from
the source, otherwise the opening's kind with a UUID prefix (as in the finding's
`items`). `exposed copper` is the kind and net of the copper found inside or near
the opening. The trailing relation distinguishes the classes a fab report uses:

- `same-net own-pad entry` — the conductor shares the opening pad's net and
  terminates inside the opening (for a track, an endpoint lies within it; for a
  via, its center does): the pad's own escape, not a defect neighbour.
- `same-net pass-through` — same net, but the track merely passes or bends across
  the opening without terminating there.
- `same-net` — same net, but the entry/pass-through distinction does not apply, for
  one of two reasons: the conductor is an area (a zone pour) or another pad, so it
  has no terminating endpoint to test; or the opening has no single owner pad (a
  merged mask region), so there is no pad to test an endpoint against — a track or
  via over such an opening has endpoints, but they are not judged.
- `different-net` — the copper belongs to another net.

While the assessment's coverage is incomplete, its findings are provisional: they
are capped at warning severity and each message says `provisional: coverage
incomplete`, so an unfinished run never inflates the error count. A closing
`mask_to_copper_openings` info finding counts the findings per opening, so one pad
with many findings reads as one opening.

### Copper on the pad's own land: `within_own_pad`

A track that enters its own pad lies partly under it, so the pad's opening covers
that part. That copper is the pad's own exposed land, and the one track width
the track puts under mask where it leaves the pad is unavoidable; JLCDFM does not
flag such an entry. Such a measurement reads `within_own_pad` at **info** (issue
#8858):

```text
Mask-to-copper overlap: within_own_pad; exposed area 0.42 mm²; beyond owner pad
copper 0 mm²; beside owner excess 0 mm²; ...; opening pad:R1/1; exposed copper
segment (net VOUT); same-net own-pad entry
```

The class is granted for what the copper does, not for touching the pad. The
copper must first be on the pad's identified net — the net pcbnew loads: a
floating stub touching only one pad loads with that pad's net; a pad with no
net never qualifies. On same-net copper, all five numbered conditions must
hold, otherwise the measurement keeps its verdict (these are the conditions
the `within_own_pad_failed_condition` field names):

1. the opening has one owner, a plain `rect`, `roundrect`, `circle` or `oval`
   pad, or a bare custom pad (such as the stock `SOT-89-3` tab, measured
   through its real copper outline; #9750), with a mask margin of 0 or more
   (padstack, chamfered and solder-mask-defined pads keep their verdict);
2. direct connection: the copper overlaps the pad's copper by more than the
   construction budget `u` (both shrunk by `u`);
3. **nothing beyond the pad is exposed**. `u` is tolerated once at the pad
   edge, so a track crossing any positive expansion ring wider than `u`
   (about 10 µm) stays an error;
4. **nothing beside the pad beyond one clean entry**. The copper under mask
   within the policy clearance (0.09 mm) of the opening may not exceed what
   one straight crossing at 45° or steeper puts there (1.45 × track width ×
   clearance). A bar wider than the pad (wider than the pad plus two
   clearances) whose copper covers the whole perimeter band instead gets that
   band itself as the allowance: it leaves the pad's own perimeter under mask,
   not a second trace, so round and square pads agree (#9750). Only a straight
   segment with an authored end inside the pad gets either allowance (the
   other end may exit, sit on the edge or be inside too). A segment with no
   end inside — lying wholly on it, straddling or passing through — gets
   none. Where the author split a straight entry makes no difference
   (#10645): the outer piece of an entry divided exactly on the pad edge has
   no end inside, but is read through its authored continuation — the one
   other same-net straight segment at that joint, of the same width and
   layer, collinear, and the only collinear forward piece there — and gets
   the same allowance when that chain ends inside the pad, its band still
   measured on its own copper. A same-net sense tap forking from that joint
   outside the checked mask band does not change this (#11459): the entry is
   still read through its chain when every other track, arc or via at the
   joint lies strictly outside the band the opening is measured against —
   further than the policy's warning clearance (0.15 mm; its clearance when
   no warning clearance is set) plus `u` from the opening — because such a
   tap adds no copper anywhere the rule measures, and the tap's copper is
   never part of the chain. A branch that comes within that band (a tap
   aimed back at the pad, or one wide enough at the fork to reach it), a
   joint with two collinear forward pieces, or a fork inside the pad still
   stops the walk. An outer piece with no such continuation still gets none;
5. for a via, its authored drill lies wholly outside the opening (a via ring
   touching the pad leaves copper beside the opening).

So these stay errors:

- a track that runs along or straddles the pad edge, or overlaps it by more than
  the allowance above (JLCDFM danger, #8914). The allowance is an **area
  budget**, not a ban on touching the edge: a straight entry may put up to
  1.45 × track width × 0.09 mm of copper under mask within 0.09 mm of the
  opening. A perpendicular entry uses 1.0 of that factor, so the rest can be
  copper beside an adjacent pad side, and the finding stays info. Measured on
  the pinned image (kicad-cli 10.0.6), 0 mm expansion: a 0.2 mm track entering
  a 1 × 1 mm rect pad perpendicular, with its centreline 0.05 mm inside the
  pad's side edge, 0.1 mm deep; a 0.4 mm track entering a 0.3 mm-wide pad
  0.1 mm deep; and a 0.3 mm track entering a 0.25 mm-wide pin 0.2 mm deep are
  all info, although the track's shoulder sits under mask against the pad's side
  at 0 mm;
- a straight **pass-through** with no end on the pad: it is not a clean entry,
  and the fab evidence does not decide it;
- an entry shallower than about 45°;
- arcs;
- vias touching the pad, because their ring leaves copper beside the opening;
- pours under and around the pad, unless they are the pad's own pour joined by
  thermal spokes (`own_pour_thermal`, below); a reviewed pour can also be
  declared instead, see below.

Same-net copper *beside* a pad without touching it is still measured at the
policy clearance. Each measurement records `exposed_beyond_owner_mm2` (copper
exposed beyond the pad) and `beside_owner_excess_mm2` (copper beside it in excess
of one clean entry), so a verdict can be audited. It also records
`within_own_pad_failed_condition` (issue #9305): the number (1-5) of the
first numbered condition above that kept a same-net, single-pad-owner
measurement from downgrading to `within_own_pad` — None when the class
qualified or was not attempted, e.g. for different-net copper or a merged
opening. The field names why the downgrade was missed, not the finding's
final disposition: another classification may still take over afterwards —
a pad tied to its own pour by thermal spokes fails condition 4 (pour ring
beside the opening) yet reads `own_pour_thermal` at info. The trailing `same-net own-pad
entry` / `same-net pass-through` label is triage text from the copper outline
and can differ from the class for very wide or very short tracks. The class uses
the track's authored ends. Evidence and per-board counts:
[mask-to-copper-own-pad-8858](../research/mask-to-copper-own-pad-8858.md).

### One terminal described by two pads

A footprint can describe one terminal as a copper-only pad with a smaller pad of
the same number — copper and mask — inside it, or as that copper-only pad under
a separate unnumbered mask-only aperture. Both plot the same films: one land,
one opening. A mask-only pad that exactly one numbered land of the same
footprint fully contains is attributed to that land as its electrical owner
(issue #10323), and the aperture keeps its own UUID in the evidence. The
own-land classes judge both descriptions against the same copper (issue
#10758): the opening's pad together with the one copper-only pad of its
terminal — same footprint, pad number and identified net — whose copper
contains the aperture and which carries no mask of its own on that side. A
track ending on that land under mask short of the opening therefore reads
`within_own_pad` at **info** through either description:

```text
Mask-to-copper disjoint: within_own_pad; exposed area 0 mm²; beside owner excess
0 mm²; ...; opening pad:U1/29; exposed copper segment (net GND); same-net
pass-through
```

The five numbered conditions above apply unchanged to that copper, under the
same clearance policy: a different-net track is an error through both
descriptions, and a pass-through or a track running along the opening's edge
keeps its verdict. The land is read through the opening's own pad alone, and
the measured verdict stands, whenever another pad of the footprint touches the
opening that is not that one copper-only pad of the terminal — a second pad of
the terminal, a pad of another number, footprint or net, copper that leaves
part of the aperture overhanging, or a pad with an opening of its own. The
fab's disposition of a track that stops under mask short of an opening has not
been observed; the class here follows the separate aperture, whose land the
same track enters. Evidence:
[mask-to-copper-own-pad-8858](../research/mask-to-copper-own-pad-8858.md#one-land-two-descriptions-issue-10758).

### Pads of one footprint: `within_own_footprint`

A footprint can put a rectangular ground pad under circular ground pads
(`RF_Module:ESP32-C3-WROOM-02`), so each circular opening exposes the rectangular
pad. When the opening is a single-pad opening (not a merged region), the
relation is `overlap`, and the conductor and the opening's owner are pads of
**one** footprint on one identical non-empty net, the measurement reads
`within_own_footprint` at **info** (issue #9420), so the evidence stays listed.
Merged openings, copper beside an opening, pads of different footprints or nets,
and any track, via or pour keep their measured verdict. The fab's own DFM view
cannot see footprints or nets, so this changes how kct reports the finding, not
whether the fab accepts the board.

The same pair rule applies to the 2 oz pad mask-bridge check inside
`physical_copper_gap` (`Pad mask bridge ... < 0.2000mm`): two pads of one
footprint on one identical non-empty net read at **info**, still listed. There
the fab evidence is located: JLCDFM measured the module's two 0.19 mm pad pairs
and rated them Good under pad spacing, with an empty Soldermask bridge row. The
rest of `physical_copper_gap` (pads of different footprints, different or
missing nets, pad-to-track/via/zone gaps) is unchanged.

### A pad's own pour joined by thermal spokes: `own_pour_thermal`

A pad inside its own same-net pour, joined to it by thermal spokes, has spoke
copper crossing the pad edge under mask. JLCDFM listed nothing for the four such
pads on board 01 (relief gaps 0.2 and 0.3 mm, 0 mm expansion; issue #8858): they
were absent from its "Solder mask opening exposing trace" list, not rated Good,
while different-net pour around the next pads was listed. Such a measurement
reads `own_pour_thermal` at **info** (issue #9284):

```text
Mask-to-copper overlap: own_pour_thermal; exposed area 0.6 mm²; beyond owner pad
copper 0 mm²; ...; opening pad:R2/2; exposed copper zone (net GND); same-net;
4 thermal spokes (declared spoke 0.3 mm, relief gap 0.2 mm)
```

All of these must hold, otherwise the measurement keeps its verdict:

- the opening has one owner, a plain `rect`, `roundrect`, `circle` or `oval` pad
  with a mask margin of 0 or more, on the zone's identified net;
- **pcbnew declares thermal relief** between the pad and this zone. The pad's own
  zone-connection override wins, then its footprint's, then the zone's setting;
  "thermal relief for through-hole pads only" counts only on a plated
  through-hole pad. The relief gap and spoke width are the pad's overrides when
  set, otherwise the zone's. A solid, "none" or unreadable connection never
  qualifies as thermal (solid has its own class, below), and a custom
  `zone_connection` DRC rule already makes the native run
  incomplete;
- **the fill shows the spokes**: it overlaps the pad by more than `u`;
- **nothing beyond the pad is exposed**, exactly as for `within_own_pad`, so pour
  or spoke copper in any positive expansion ring wider than `u` stays an error;
- **within the examined band only spokes**. The band is the policy's warning
  clearance (0.15 mm for JLCPCB), or its danger clearance when it has no warning
  tier. Every connected piece of fill under mask within that band of the opening
  must touch the pad, run out to the band's outer edge, meet each edge of the
  band along at most 1.45 × spoke width, not wrap around the pad, and hold at
  most 1.45 × spoke width × band. There are 1 to 4 such spokes and nothing else.

So the copper this class excuses is the spokes and only the spokes: each spoke's
crossing of the pad edge out to 0.15 mm. The pour body must lie at least 0.15 mm
from the opening. These stay errors:

- a thermal declaration whose fill is solid around the pad, and a solid
  declaration whose fill shows spokes or no join;
- a same-net pour not connected to the pad, a separate same-net zone or island
  beside the opening, or extra copper of the same zone in the band;
- a pour body inside 0.15 mm of the opening, even with spokes. The fab result
  covers relief gaps of 0.2 and 0.3 mm only; board 04's 0.1 mm relief gaps stay
  errors;
- spokes wider than declared, or more than four pieces in the band;
- pour copper exposed through a positive expansion;
- different-net pour, which keeps its measured verdict (a pour 0.13 mm from a
  different-net opening is a warning, as JLCDFM rates it).

The measurement records `pour_spokes`, `pour_relief_gap_mm` and
`pour_spoke_width_mm`; for this class `beside_owner_excess_mm2` is the non-spoke
copper found in the band (0).

### A pad solid-connected to its own pour

A same-net zone the pad is **solid**-connected to is `own_pour_solid` at info
(Issue #9436). JLCDFM (`--mfr jlcpcb`, 2026-11-18) reported 0 danger / 0 warning
for 13 such pads at 0 mm expansion. The conditions are those above except the
spoke band, which does not apply (a solid pour body lies inside it):

- a plain pad with a mask margin of 0 or more;
- the *effective* connection is solid: the pad's override, else its footprint's,
  else the zone's; "thermal relief for through-hole pads only" counts as solid on
  an SMD pad;
- the fill overlaps the pad by more than `u` and nothing is exposed beyond the pad;
- every piece of the zone within the examined band touches the pad, so a
  disconnected same-zone island beside the opening stays an error;
- the fill joins the pad continuously. A relief spoke has parallel sides at the
  pad rim and widens into the body of the pour beyond the gap. The checker
  follows those sides in the actual fill, even when the zone clips a relief
  or the gap differs from its setting. A neighbouring clearance cutout can
  leave a solid connection, as can a narrow zone running through the pad.

An unconnected same-net pour, a positive expansion with pour in the ring,
different-net pour and unreadable connection data stay errors. The measurement
has no `pour_*` fields.

### A hand-soldered wire land: `within_solder_land`

A formed wire can end on a paste-free land — copper and mask, no paste — that
a same-net trace widens at or passes through. Read as an ordinary pad that is a
pass-through: nothing exposed beyond the pad, yet copper beside the opening
beyond one clean entry, an error. When the owner declares that land on the
wire's `<board>.reinforcement.json` record, `mask_to_copper` measures it as a
contact of its own (Issue #11294). A record may carry `lands`, one entry per
land, in the sidecar's sheet-absolute coordinates like `anchors`:

```json
"lands": [
  {
    "ref": "J1", "pad": "2",
    "contact": [{"x": 97.7945, "y": 105.0}, {"x": 102.2055, "y": 105.0},
                {"x": 102.2055, "y": 107.0}, {"x": 97.7945, "y": 107.0}],
    "tail": {"points": [{"x": 100.0, "y": 106.0}, {"x": 106.0, "y": 106.0}]}
  }
]
```

`ref`/`pad` name the native pad (an optional `side`, `"F"` or `"B"`, must agree
with the record's `layer`, which with the record's `net` fixes the face and
net); `contact` is the bounded surface the owner means to expose; `tail` is
the physical wire that terminates on it — a polyline, swept to `tail.width_mm`
(else the record's `bare_diameter_mm`, else its gauge's bare diameter). A
track continuing beyond the land is not the tail.

The declaration is an inspection request, not an exemption on its word. It is
**verified** only when the board proves all of it:

1. exactly one native pad answers to `ref`/`pad` — none is a stale declaration,
   several (repeated pad numbers) an ambiguous one — and it carries the
   record's net, copper and mask on the record's face;
2. the native worker's positive paste evidence (`paste_layers`) lists no paste
   layer of that face; a worker that reported none proves nothing;
3. the pad's plotted mask opening lies inside the declared `contact`;
4. the opening exposes no copper of another net, and same-net copper on the
   layer backs all of it — the **unsupported area** is zero;
5. an endpoint of the declared `tail` lies on the opening;
6. the tail's swept envelope clears every conductor not on the record's net by
   the policy clearance, outside the construction budget;
7. the opening is not bridged: another mask opening on the face stands off by
   more than the budget (the **mask web**).

A verified land's same-net `segment`, `arc`, `via` or `zone` exposed inside the
contact is `within_solder_land` at **info**, measured and kept, and its finding
names the land and run:

```text
Mask-to-copper overlap: within_solder_land; exposed area 1 mm²; beyond owner pad
copper 0 mm²; beside owner excess 0.115 mm²; ...; opening pad:J1/2; exposed copper
segment (net PGND); same-net pass-through; reinforce run PGND_BUS; solder land pad:J1/2
```

Copper of another net, a pad, and copper outside the contact keep their verdict
on the same opening. One `mask_to_copper_solder_land` finding per declared land
carries the inspection record, and the same fields sit in `intent_audit`
(`kind: "solder_land"`):

```text
Solder land pad:J1/2 (reinforce run PGND_BUS) verified; opening 8.822 mm² within
the declared contact; unsupported 0 mm²; foreign copper clearance 5.155 mm from
the wire envelope; mask web 4 mm; paste-free; tail on land
```

A refuted declaration clears nothing and names the condition that failed: at
**error** when the board is at fault (an opening wider than the declared contact
or its copper backing, foreign copper exposed under the opening or too close to
the wire envelope, a bridged mask opening, paste on the contact), at **warning**
when the declaration itself does not hold (a stale or ambiguous pad, a
mismatched net or face, a tail that misses the land, a malformed entry, or an
incomplete assessment, which verifies nothing). Either way the pad keeps its
ordinary findings above. An undeclared pad of the same shape on the same board
is unchanged.

`lands` and `formed_tails` describe two different ends of a wire, not one land
declared twice. A `lands` entry is a land on the recorded wire's own face,
which is why its optional `side` must agree with the record's `layer`; a
`formed_tails` entry (see `pcb reinforce` in the
[CLI reference](../reference/cli.md#pcb)) is a tail that passes through the
board and emerges on the *opposite* copper face, ending on a land there. One
pad is therefore never named by both keys in one record: `mask_to_copper`
resolves a land on the record's face, while the courtyard rule resolves a
tail's terminal and land on `tail.layer`. Both are drawing-sourced, and a
`reinforce` re-scan that regenerates a record from board copper carries both
over from the record it replaces, unless the new record supplies its own
(Issue #11340).

### A surface-soldered strip between two occupied lands: `within_surface_strip`

A mask line can expose a same-net span on purpose between two component lands
whose bores the component's own leads already occupy (Issue #11472). A wire
laid on the surface and soldered onto the exposed lands and trace has no drilled
anchor and no qualified current path, so it belongs in neither `wires` nor the
ampacity check. Declare the strip in a top-level `surface_strips` list of
`<board>.reinforcement.json`, beside a `wires` list that may be empty:

```json
{
  "version": 1,
  "wires": [],
  "surface_strips": [
    {
      "layer": "B.Mask",
      "graphic_uuid": "72aa04a6-05d0-4a28-beef-27e9b3a63731",
      "pads": [{"ref": "Q2B", "pad": "3"}, {"ref": "Q2A", "pad": "3"}]
    }
  ]
}
```

`layer` is `F.Mask` or `B.Mask`; `graphic_uuid` is the board-level `gr_*` mask
graphic; `pads` are exactly two distinct footprint pads. The declaration is an
inspection request, never an exemption on its word: it is verified against the
native design, and the first condition that fails is the reason reported.

- the entry is well formed, no other entry declares the same graphic, and the
  graphic is attributed to no reinforce run in `wires`;
- the mask assessment's coverage is complete;
- the graphic is a board-level, non-text graphic that plots mask on that layer;
- each pad resolves to exactly one native pad, both on one identified net, with
  copper and mask on that face;
- the plotted opening joins both pads' openings and copper, and stands off every
  other mask opening by more than the construction budget;
- the opening exposes no copper of another net;
- same-net copper under the opening is one continuous connection between the
  two pads, and backs all of the opening (unsupported area zero).

On a verified strip the two pads' copper and the same-net routing
(`segment`, `arc`, `via`, `zone`) that the opening overlaps are
`within_surface_strip` at **info**, measured and kept, and the finding names the
strip:

```text
Mask-to-copper overlap: within_surface_strip; exposed area 1.12 mm²; ... opening gr_line[72aa04a6];
exposed copper segment (net SRC_NEG); ... surface strip strip:72aa04a6
```

Foreign-net copper (overlapping, touching or inside the clearance band), a pad
that is not one of the two declared, copper beside the strip, and every finding
on the two pads' *own* openings keep their measured verdict.

Each declaration adds one `mask_to_copper_surface_strip` finding and an
`intent_audit` entry (`kind: "surface_strip"`) with the opening area, unsupported
area, mask web and net. It is **info** when verified. A rejected declaration
clears nothing and leaves every `mask_to_copper` finding standing: **error** when
the board is at fault (a strip that does not join both pads, an unbacked strip,
disconnected backing copper, foreign-net exposure, a bridged third opening) and
**warning** when the declaration or the coverage does not hold (a malformed
entry, a stale graphic UUID, a stale or ambiguous pad, mismatched or unnamed
nets, a duplicate or conflicting declaration, incomplete coverage).

A declared strip confers **no** wire-anchor treatment and **no** ampacity credit:
`surface_strips` is a sibling of `wires`, which no `reinforcement_incomplete`,
`path_ampacity` or courtyard check reads, and the occupied bores remain the
component's. Sidecar writers (`pcb reinforce`, `--clear`, `pcb center-on-sheet`)
carry `surface_strips` through unchanged; none generates or repairs one.

## Declare a particular connected escape

The owning pad is excluded only by its source UUID. Other copper remains eligible
for a finding even when it has the same net or overlaps the owning pad. A pad
number is not a unique source identity.

An intentional escape declaration must identify one pad, one directly connected
conductor (`segment`/`arc`/`via`/`zone`), the mask side and a rationale. A
`zone` is declarable when it is the pad's own same-net pour: the direct
connection is proven by the pad's copper overlapping the zone's fill region on
the declared copper side, beyond the geometric uncertainty. First run the check
without intent, review its measurements and save its binding. Then add a
declaration using that exact binding. For example, the Python API can construct
and audit it:

```python
from kicad_tools.validate.mask_copper import (
    MaskCopperPolicy,
    MaskEscapeIntent,
    check_mask_to_copper,
)

policy = MaskCopperPolicy(
    0.1, "Fictional test specification, section 3", "Example process only", "example-1"
)
native = {"native_python_command": ["/path/to/kicad/python3"]}
initial = check_mask_to_copper("board.kicad_pcb", policy, **native)
if initial.coverage != "complete":
    raise RuntimeError(initial.reasons)

# Replace these with reviewed UUIDs from the assessment/source PCB.
intent = MaskEscapeIntent(
    binding=initial.binding,
    owner_uuid="00000000-0000-0000-0000-000000000001",
    conductor_uuid="00000000-0000-0000-0000-000000000002",
    mask_side="F.Mask",
    rationale="Reviewed direct escape from this pad",
)
reviewed = check_mask_to_copper("board.kicad_pcb", policy, [intent], **native)
print(reviewed.to_dict())
```

For CLI use, insert `intent.to_dict()` into the request's `intents` array. The
serialized declaration has `binding`, `owner_uuid`, `conductor_uuid`, `mask_side`,
`rationale` and `scope` (currently `connected_escape`). Binding contains SHA256
values for the PCB, project, custom rules and export profile; absent sidecars
are represented by `null`. Keep the same native options when creating and using
an intent.

Changing source bytes, adding/removing sidecars or changing the bound export
profile invalidates the old declaration. Rejected declarations remain in
`intent_audit` with their reason and never suppress a measurement. Same-net
membership alone is insufficient: the checker also requires direct physical
connection on the selected copper side. Accepted declarations retain the measured
exposure with disposition `intentional`; they do not erase it.

Merged openings can create opening area beyond individual openings. Those
regions retain the contributing source identities and are not assigned to one
owner. A single-pad escape declaration does not waive a merged-region finding.

## Interpret results

Measurements record location in millimetres, mask side, copper layer, opening and
conductor UUIDs, clearance in millimetres and exposed area in square millimetres.
Exposure area is not penetration depth. Relations are `disjoint`, `touching` or
`overlap`; dispositions are `violation`, `uncertain`, `warning`, `intentional`,
`within_own_pad`, `within_reinforce_run`, `within_solder_land`,
`within_surface_strip`, `own_pour_thermal` or `own_pour_solid`.

The comparison uses a recorded numerical construction budget, including native
polygon approximation and Gerber reconstruction. A result at the threshold,
within that budget, is uncertain and cannot establish a pass. This numerical
budget is not a fabrication tolerance or an exception to the process policy.
Negative expansion is recorded as mask-defined geometry, with expansion
provenance; that classification does not excuse exposure of neighboring copper.

Coverage is `complete`, `incomplete` or `not_run`. Always inspect coverage and
`passed`, not only the number of violations. Missing policy, native failures,
unsupported attribution, ambiguous identities or changed source inputs cannot
produce a clean assessment. Proven measurements may accompany incomplete
coverage and remain useful for investigation.

The checker stages immutable PCB/project/rule bytes, exports all four outer mask
and copper layers, and reads individual native objects by UUID in full board
context. It does not save or refill the authored board. Native object attribution
retains overlapping conductors independently; subtracting an owning pad from a
whole copper union would lose that evidence. Whole-layer agreement is an
additional coverage check, not proof of ownership.

Native objects on the inspected layers are checked against the source inventory
before any owning-pad exclusion. Uninventoried objects (including copper targets
and dimensions) make coverage incomplete even when other copper hides them in
the whole-layer union. This does not qualify their individual geometry.

Native support and context gaps are reported explicitly. For example, plotted
text with unresolved project/CLI variables requires additional context and cannot
be treated as fully attributed merely because other copper covers it. Inspect
the retained Gerbers, source hashes and native object provenance when reviewing
results. A passing assessment applies to its recorded inputs and supplied policy;
it is not supplier approval or qualification of an entire manufacturing order.

### Review nominal exposure and the outgoing artwork

In stdout JSON and the saved report, each `mask_copper_assessments[].nominal_exposure`
summarizes the board and its two faces. Start with `opening_counts`. Each connected
plotted opening counts once, including a quiet land. Each face lists its openings
with their bounds in mm, source instance UUIDs, land reference and net. Merged
regions and mask-only pads without a proven land are unresolved. Exclusions list
the source UUID and reason, including unnetted pads, mechanical holes and graphics.

For a matched land, `land_covers_opening` describes full containment.
`minimum_land_border_mm` gives the shortest distance from the contained opening
to any edge of the owning pad copper, including an interior cutout. Coincident
edges give zero. An opening extending beyond the land has a null border.
Both fields are null for unavailable ownership. Compare these nominal dimensions
with the selected fabricator’s registration allowance and intended pad style.

`finding_counts` counts opening–conductor measurements. Follow the zero-based
`measurement_indices` on an opening or in a face's category to the assessment's
full `measurements` array. Two traces on one land can contribute two findings.
`measured_opening_counts` gives the denominator of fully evaluated matched
openings and the number of those openings exposing each kind of copper. For
example, two foreign-net traces crossing one land count as two findings and
one exposed opening. Zeros for this subset apply only to its evaluated lands.

| Category | Nominal geometry on a matched land |
| --- | --- |
| `foreign_net` | Any positive intersection of other-net copper with the opening, including inside the land. |
| `same_net_beyond_land` | Positive area of same-net copper inside the opening and outside the owning land. |
| `registration_or_near_pad_only` | A policy violation, uncertain measurement or warning with neither nominal exposure. Inspect clearance and beside-owner excess. |
| `no_nominal_exposure` | A measured pair with neither nominal exposure nor a near-pad policy finding. |
| `unevaluated` / `excluded` | Ownership, net or geometry was insufficient to classify the pair, or the opening was outside the component check. |

Areas use mm² and distances use mm. The nominal area threshold is zero, so
touching alone contributes no exposure. The report records the assessor's
construction uncertainty in mm. A same-net trace can have positive opening
overlap, zero beyond-land area and positive beside-owner excess. Its clearance
can still fail the configured fabrication policy. Use the assessment's
`policy`, `coverage`, `passed` and measurement dispositions for sign-off.
Physical registration on a manufactured board requires separate evidence.

Check each face's `status`. With partial coverage, positive finding counts are
observations and an unknown total is `null`. A missing layer or a legacy report
without an aperture inventory cannot establish zero exposure. An unevaluated
area in a measurement remains `null`.

The artwork source `internal_replot` identifies the checker's Gerbers. To compare
an outgoing ZIP, identify each member by layer and hash its uncompressed file
bytes, for example `unzip -p order.zip 'board-F_Cu.gbr' | sha256sum` for a
known, unique front copper member. Compare with `faces["F.Mask"].gerber_sha256`
for both F.Cu and F.Mask, then repeat for B.Cu and B.Mask under B.Mask.
Only two matching digests bind that face's result to the outgoing files.
A missing, ambiguous or different member leaves that face unverified.
