"""Explicit process policy and source-qualified solder-mask exposure assessment.

Outside ``--mfr`` this check is opt-in. Neither a manufacturer's generic mask
expansion nor a mask-web width supplies a mask-to-copper process clearance
requirement; ``default_request_for_manufacturer`` supplies an explicit, cited
interim policy for manufacturers whose process limit has been observed
(issue #8842).

Finding message format (issue #9038)
====================================

Each ``mask_to_copper`` finding reads::

    Mask-to-copper <relation>: <disposition>; [provisional: coverage incomplete;]
    exposed area <A> mm²; assessment measurement <N>; opening <owner>;
    exposed copper <kind> (net <net>); <net relation>

``<owner>`` is ``pad:<ref>/<num>`` when the opening's owner pad could be
identified from the source footprint reference and pad number, otherwise the
opening's inventory kind with an eight-character UUID prefix (``pad:rect[4f2c1a9b]``,
``merged_region[...]``). ``<kind>`` is the exposed conductor's inventory kind
(``segment``, ``arc``, ``via``, ``zone``, ``pad:...``); a ``zone`` (a pad's own
same-net pour) is also declarable through a ``MaskEscapeIntent``.
``<net relation>`` is one of

- ``same-net own-pad entry`` -- the conductor shares the opening owner's net
  and has an endpoint in or on the opening. Straight segments use their
  authored endpoints. Without source endpoints, segments and arcs use the
  farthest pair of points on the conductor boundary. A via uses its center.
  An endpoint exactly on the opening boundary counts as in it (a closed-set
  test): an escape that stops on its own pad's edge is the pad's own escape,
  and the repairer carries it on into the pad as one (issue #9939). A
  strict test withholds that repair (measured on the pinned image, issue
  #11038). A straight segment's authored end on the boundary counts as in it
  only when the segment meets the boundary there: when its centreline runs
  along the edge it sits on (parallel to a boundary segment through the end
  within 5 degrees), it skims the opening without crossing into it and reads
  ``same-net pass-through`` instead (issue #11048) -- the label the
  repairer's mirror elbow flip is offered to. An end strictly inside is
  always an entry. ``_within_own_pad`` condition 4 is stricter -- an
  edge-sitting end is not inside the pad -- so such a finding reads
  ``own-pad entry`` and keeps its measured verdict, which is the intended
  pairing: the label says what the copper is, the class whether it is clean.
  This is a track entering or leaving its
  own pad, the shape a fab reports when the exposure is the pad's own escape.
- ``same-net pass-through`` -- same net, but no endpoint inside: the track
  passes or bends across the opening without terminating there, or hugs its
  own pad's edge with an end on it (issue #11048).
- ``different-net`` -- the conductor's identified net differs from the
  opening owner's.
- ``same-net`` -- same net, but the entry/pass-through distinction does not
  apply, for one of two reasons: the conductor is an area (``zone``) or another
  pad, so it has no terminating endpoint to test; or the opening has no single
  owner pad (a ``merged_region``), so there is no pad to test an endpoint
  against -- a ``segment``/``arc``/``via`` over such an opening has endpoints,
  but they are not judged.
- (omitted) -- the conductor's net is unidentified, or none of the opening's
  contributors has an identified net.

While ``assessment.coverage != "complete"`` the findings are provisional:
severity is capped at ``warning`` (never ``error``) and each message carries
``provisional: coverage incomplete``, so an incomplete run never inflates the
error count. A closing ``mask_to_copper_openings`` info finding summarizes the
measurements per opening, so one pad with many findings reads as one opening.

Copper on the pad's own land (issue #8858)
==========================================

A same-net track that enters its pad lies partly *under* the pad, so the
opening covers that part -- but it is the pad's own exposed land, and the one
track width it puts under mask where it leaves the pad is unavoidable. Such a
measurement's disposition is ``within_own_pad`` and its finding is ``info``.
The class is granted for what the copper *does*, never merely for touching
the pad (``_within_own_pad`` states the conditions): a plain pad shape, or a
custom pad through its real copper outline (issue #9750), with a
non-negative margin; the same identified net; a proven direct overlap; nothing
exposed beyond the pad (the construction budget ``u`` tolerated once); and no
copper under mask within the danger clearance beside the opening beyond what
one straight entry at 45 degrees or steeper puts there. Only a straight
segment with at least one authored end strictly inside the pad gets that
allowance (issue #9261) -- or, when its copper already covers the whole
perimeter band, the allowance is that band itself: a bar wider than the pad
leaves the pad's own perimeter under mask, not a second trace, so round and
square pads agree (issue #9750). Where the author split a straight entry
makes no difference (issue #10645): an outer piece divided out exactly on
the pad edge has no end inside, so it is read through its authored
continuation -- the one other same-net straight segment at the joint, same
width and layer, collinear, unbranched at every joint followed -- and gets
the same allowance when that chain ends inside the pad, its band still
measured on its own copper. An edge-ending piece with no continuation, a
bend, a change of width or layer and a branch at the joint are not that
entry. So a track that straddles, runs along or passes through the pad, a
shallower entry, an arc, a via or pour touching the pad (ring copper beside
the opening), a positive expansion ring wider than ``u``, solder-mask-defined,
padstack and chamfered pads, pads with no net, and any different-net copper
all keep their measured verdict.
``exposed_beyond_owner_mm2`` and ``beside_owner_excess_mm2`` record the two
measured quantities. For a same-net segment with a resolved land,
``outside_land_trace_clearance_mm`` is the nominal edge distance from the
plotted opening to the trace copper outside that land. A value of zero is
contact or overlap. A trace contained by the land sets ``trace_entirely_on_land``
and has no distance. These diagnostics use the attributed polygons.
``within_own_pad_failed_condition`` names the
``_within_own_pad`` docstring condition (1-5) that kept a same-net,
single-pad-owner measurement from downgrading to ``within_own_pad`` -- None
when the class qualified or was not attempted (issue #9305). The field names
why the downgrade was missed, not the finding's final disposition: another
classification may still take over afterwards, e.g. a pad tied to its own
pour by thermal spokes fails condition 4 yet reads ``own_pour_thermal`` at
info. "Same net" is the net pcbnew loads, which assigns a floating stub
touching one pad to that pad's net.
Evidence: ``docs/research/mask-to-copper-own-pad-8858.md``.

One terminal described by two pads (issue #10758)
================================================

A footprint can describe one terminal as a copper-only pad with a second pad
of the same number -- copper and mask -- inside it. Its films are those of the
separate mask-only aperture that ``_separate_mask_land`` resolves to its
unique land (#10323): one land, one opening. The own-land classes therefore
judge both descriptions against the same copper (``_compound_land_copper``):
the opening's pad together with the one copper-only pad of its terminal --
same footprint, pad reference and identified net -- whose copper contains the
aperture and which carries no mask material of its own on that side. A track
ending on that land under mask short of the opening is ``within_own_pad``
through either description; a different-net track is an error through both. A
second pad of the terminal at the opening, a pad of another number, footprint
or net, copper that leaves the aperture overhanging and a pad with an opening
of its own leave the opening on its own pad's copper, and the measured
verdict. The opening keeps its own identity in the evidence either way.

Copper a reinforce wire run exposes on purpose (issue #9315)
============================================================

``kct pcb reinforce`` (#8743) strips the solder mask along a wire run and
leaves its anchor vias untented; ``reinforcement_incomplete`` (#8746)
requires those openings to be continuous -- and ``mask_to_copper`` then
failed the same board for having them (board-level ``gr_line``/``gr_circle``
openings carry no native net, so the run's own copper measured as an
ordinary violation). When ``<board>.reinforcement.json`` records the runs,
each run's openings are attributed to their sidecar record -- a strip
``gr_line`` piece belongs to the run through mask continuity (#9315): it
lies within the strip tolerance of a recorded anchor point or of a piece
already in the run's chain, seeded at anchors a same-net hole really
stands on -- anchor flashes and end-hole rings sit within the strip
tolerance of a recorded anchor point -- and the measurement's owner net
becomes the run's net instead of ``null``. A same-net via or a
gauge-sized ``gr_circle`` hole whose centre stands on the strip mid-run (and
its mask circle on the far side) is attributed (#9444). The run's own track (wholly
under its strip, or entering one of its anchors), its anchor vias, and a
same-net pad standing on the run (the strip passes over its copper, or
the pad is itself an anchor) measure as disposition
``within_reinforce_run`` -- info, like ``within_own_pad``. Copper of a
different net within a strip's clearance band stays an error, and
same-net copper that is not the run's (a neighbouring track the strip
clips, or a trace wholly under an unrelated opening elsewhere on the
board) stays at its current severity: that is the hazard a strip can
actually create. With no sidecar, or no matching record, nothing changes.

A hand-soldered wire land (issue #11294)
========================================

A formed bus wire can end on a paste-free rectangular land -- copper and
mask, no paste -- that a same-net trace widens at or passes through, and
``mask_to_copper`` failed it as an ordinary pad entry: nothing exposed
beyond the pad, yet copper beside the opening beyond one clean entry. The
owner declares that land on the wire's sidecar record
(``lands`` in ``<board>.reinforcement.json``, see
:func:`solder_land_declarations`): the native pad by footprint reference and
pad number, the face and net through the record, a bounded ``contact``
polygon and the physical ``tail`` that terminates on it. A track that
continues beyond the land is not the tail. The declaration is an inspection
request, never an exemption on its word: ``_solder_lands`` verifies it
against the native design -- one unambiguous pad on the record's net, face
and copper; positive paste evidence from the native worker (``paste_layers``;
a worker that reported none proves nothing); the plotted opening inside the
declared contact; no copper of another net under it and same-net copper
backing all of it; the tail's endpoint on the opening; the tail's swept
envelope clearing every other net's copper by the policy clearance; and a
mask web to every other opening on the face. A verified land's same-net
routing (``segment``, ``arc``, ``via``, ``zone``) exposed inside the contact
is ``within_solder_land`` at info, measured and kept as evidence, and its
findings name the land and the run. Different-net copper, a pad, and copper
outside the contact keep their verdict. A rejected declaration clears
nothing and reports why (``mask_to_copper_solder_land``): an error when the
board is at fault, a warning when the declaration is stale, ambiguous or
otherwise does not hold. Undeclared pads are unchanged.

A surface-soldered strip between two occupied lands (issue #11472)
==================================================================

A mask line can expose a same-net span on purpose between two component lands
whose bores are already occupied by the component's own leads, so a wire laid
on the surface and soldered onto the exposed lands and trace has nothing to do
with a drilled anchor or a qualified current path. The owner declares the strip
in the sidecar's top-level ``surface_strips`` list (a sibling of ``wires``, so
no wire, ampacity, courtyard or export consumer ever reads it and the
declaration confers no anchor treatment and no ampacity credit): the mask
layer, the board-level graphic's UUID and exactly two footprint pads
(:func:`surface_strip_declarations`). ``_surface_strips`` verifies it against
the native design -- the graphic is a board-level, non-text mask graphic that
plots mask on that layer and is attributed to no reinforce run; both pads
resolve unambiguously, share one identified net and carry copper and mask on
that face; the plotted opening joins both pads' openings and copper and no
third opening; it exposes no copper of another net and is backed entirely by
same-net copper; and that copper is one continuous connection between the
two pads. A verified strip's overlapping same-net routing and the two pads'
copper it exposes is ``within_surface_strip`` at info, measured and kept as
evidence. Foreign-net copper, a third pad, copper beside the strip and every
finding on the two pads' *own* openings keep their verdict. A rejected
declaration clears nothing and reports why (``mask_to_copper_surface_strip``):
an error when the board is at fault, a warning when the declaration or the
coverage does not hold.

A pad of the same footprint (issue #9420)
=========================================

A footprint can carry a rectangular ground pad with circular thermal pads on
it (``RF_Module:ESP32-C3-WROOM-02``); each circular opening exposes the
rectangular pad's copper. When the opening is a single-pad (not merged)
opening, the relation is ``overlap``, and the conductor and every opening
owner are **pads of one footprint** on one identical non-empty net, the
measurement is ``within_own_footprint`` at info (kept visible, never dropped).
A merged opening, copper beside the opening (``touching``/``disjoint``), pads
of different footprints or nets, and any track, via or pour keep their
measured verdict. This is a presentation change on the kct side only; no fab
row confirms the fab passes these pads (see the issue).

A pad's own pour joined by thermal spokes (issue #9284)
=======================================================

A same-net ``zone`` whose only copper under mask beside a plain pad's opening is
that pad's thermal spokes is ``own_pour_thermal`` at info: pcbnew declares
thermal relief between the two, the fill overlaps the pad, nothing is exposed
beyond the pad, and within the examined band (the warning clearance, else the
danger clearance) the fill is 1 to 4 spoke crossings of at most the declared
spoke width and nothing else, so the pour body lies beyond the band
(``_own_pour_thermal``). JLCDFM listed no item for that shape on board 01
(relief gaps 0.2 and 0.3 mm, 0 mm expansion). A solid connection, an
unconnected same-net pour, a pour body inside the band, pour exposed by a
positive expansion and different-net pour keep their measured verdict.

A pad solid-connected to its own pour (issue #9436)
===================================================

A same-net ``zone`` that is the pour a plain pad is *solid*-connected to is
``own_pour_solid`` at info. JLCDFM on the consumer board that exposed this
(13 pads solid in their own-net pour, 0 mm expansion) reported 0 danger and 0
warning, so the "solid is untested" reason that kept it an error no longer
holds. Every condition is required (``_own_pour_solid``): the pad is a plain
shape with a non-negative mask margin; its *effective* zone connection (pad
override, else footprint, else zone, as ``_declared_thermal`` resolves it) is
solid, a "thermal for through-hole" setting on an SMD pad counting as solid;
the fill overlaps the pad beyond ``u``, nothing of it is exposed beyond the
pad, every piece of it within the examined band touches the pad (no same-zone
island), and its connections at the pad rim are not solely narrow passages
that widen into the pour beyond a relief gap. A
declared-solid pad whose fill shows spokes or no join, an island, an
unconnected same-net pour, a positive expansion with pour in the ring and a
different-net pour keep their measured verdict.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .mask_copper_exposure import construction_uncertainty_mm, nominal_exposure, opening_inventory

if TYPE_CHECKING:
    from .violations import DRCResults


@dataclass(frozen=True)
class MaskCopperPolicy:
    clearance_mm: float
    source: str
    process: str
    revision: str
    # Optional advisory tier (issue #8842): measurements at or above
    # ``clearance_mm`` but within this distance are warnings, never failures.
    warning_clearance_mm: float | None = None

    def __post_init__(self):
        if (
            isinstance(self.clearance_mm, bool)
            or not math.isfinite(self.clearance_mm)
            or self.clearance_mm < 0
        ):
            raise ValueError("Mask-to-copper clearance must be finite and nonnegative")
        if self.warning_clearance_mm is not None and (
            isinstance(self.warning_clearance_mm, bool)
            or not math.isfinite(self.warning_clearance_mm)
            or self.warning_clearance_mm < self.clearance_mm
        ):
            raise ValueError("Mask-to-copper warning clearance must be finite and >= clearance")
        if any(
            not isinstance(v, str) or not v.strip()
            for v in (self.source, self.process, self.revision)
        ):
            raise ValueError("Mask-to-copper policy requires source, process and revision")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class MaskSourceBinding:
    source_sha256: str
    project_sha256: str | None
    rules_sha256: str | None
    export_profile_sha256: str

    def __post_init__(self):
        import re

        for value in (
            self.source_sha256,
            self.project_sha256,
            self.rules_sha256,
            self.export_profile_sha256,
        ):
            if value is not None and (
                not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
            ):
                raise ValueError("Malformed source binding SHA256")
        if self.source_sha256 is None or self.export_profile_sha256 is None:
            raise ValueError("Source and export binding are required")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class MaskEscapeIntent:
    binding: MaskSourceBinding
    owner_uuid: str
    conductor_uuid: str
    mask_side: str
    rationale: str
    scope: str = "connected_escape"

    def __post_init__(self):
        if (
            self.mask_side not in ("F.Mask", "B.Mask")
            or self.scope != "connected_escape"
            or not isinstance(self.rationale, str)
            or not self.rationale.strip()
        ):
            raise ValueError("Intent needs a mask side, connected_escape scope and rationale")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class MaskCopperMeasurement:
    opening_uuids: tuple[str, ...]
    conductor_uuid: str
    mask_side: str
    copper_layer: str
    location_mm: tuple[float, float]
    clearance_mm: float
    exposed_area_mm2: float
    relation: str
    disposition: str
    uncertainty_mm: float
    opening_kind: str
    mask_defined: bool
    margin_provenance: str
    rationale: str | None = None
    negative_expansion: bool = False
    # Triage metadata (issue #9038). All optional so a v1 payload without
    # them loads unchanged; None means "not determined at measurement time".
    owner_net: str | None = None
    conductor_net: str | None = None
    conductor_kind: str | None = None
    same_net: bool | None = None
    own_pad_entry: bool | None = None
    owner_ref: str | None = None
    # Issue #8858: copper exposed beyond the owner pad's own copper, mm²; None
    # when there is no single pad owner or no overlap. Optional, like the
    # #9038 fields, so a v1 payload without it loads unchanged.
    exposed_beyond_owner_mm2: float | None = None
    # Issue #8858: copper under mask in the danger band beside the opening, in
    # excess of one clean entry crossing (mm²); None when not evaluated.
    beside_owner_excess_mm2: float | None = None
    # Issue #9315: the reinforce wire run that owns this opening, when the
    # opening was attributed to a ``<board>.reinforcement.json`` record.
    # Optional, like the other triage fields, so a v1 payload loads unchanged.
    owner_run: str | None = None
    # Issue #11294: the declared hand-soldered wire land (``pad:<ref>/<num>``)
    # whose opening this measurement is taken on, when that land's
    # declaration verified. Optional, like the other triage fields.
    owner_land: str | None = None
    # Issue #11472: the declared surface-soldered mask strip
    # (``strip:<graphic uuid prefix>``) whose opening this measurement is taken
    # on, when that declaration verified. Optional, like the other triage fields.
    owner_strip: str | None = None
    # Issue #9284: for an ``own_pour_thermal`` measurement, the number of
    # thermal spokes found crossing the examined band, and the pad's declared
    # effective relief gap and spoke width (mm). None otherwise.
    pour_spokes: int | None = None
    pour_relief_gap_mm: float | None = None
    pour_spoke_width_mm: float | None = None
    # Issue #9374: every distinct owner net of the opening, sorted. ``owner_net``
    # is None when a merged region is owned by pads on 2+ nets, so the net
    # signature built from it alone collapsed to the conductor net and hid a
    # different-net exposure behind a same-net allowance entry. Empty means
    # "not recorded" (a payload written before this field loads unchanged).
    owner_nets: tuple[str, ...] = ()
    # Issue #9305: for a same-net conductor measured against a single pad
    # owner, the docstring condition (1-5) of ``_within_own_pad`` that kept
    # the measurement from downgrading to ``within_own_pad``; None when the
    # conductor qualified or the downgrade path was not attempted. Optional,
    # like the other triage fields, so a v1 payload without it loads unchanged.
    within_own_pad_failed_condition: int | None = None
    # Distance to the closest part of a same-net trace outside the owning
    # land. A fully contained trace has no outside point to measure.
    trace_entirely_on_land: bool | None = None
    outside_land_trace_clearance_mm: float | None = None

    def __post_init__(self):
        if self.disposition not in (
            "violation",
            "uncertain",
            "intentional",
            "warning",
            "within_own_pad",
            "within_reinforce_run",
            "within_solder_land",
            "within_surface_strip",
            "own_pour_thermal",
            "own_pour_solid",
            "within_own_footprint",
        ) or self.relation not in ("overlap", "touching", "disjoint"):
            raise ValueError("Invalid mask measurement disposition/relation")
        if self.mask_side not in (
            "F.Mask",
            "B.Mask",
        ) or self.copper_layer != self.mask_side.replace(".Mask", ".Cu"):
            raise ValueError("Invalid mask/copper side pairing")
        values = (*self.location_mm, self.clearance_mm, self.exposed_area_mm2, self.uncertainty_mm)
        if (
            any(isinstance(v, bool) or not math.isfinite(v) for v in values)
            or min(self.clearance_mm, self.exposed_area_mm2, self.uncertainty_mm) < 0
        ):
            raise ValueError("Invalid mask measurement units/value")
        for value in (
            self.owner_net,
            self.conductor_net,
            self.conductor_kind,
            self.owner_ref,
            self.owner_run,
            self.owner_land,
            self.owner_strip,
        ):
            if value is not None and not isinstance(value, str):
                raise ValueError("Invalid mask measurement triage metadata")
        if not isinstance(self.owner_nets, tuple) or any(
            not isinstance(n, str) for n in self.owner_nets
        ):
            raise ValueError("Invalid mask measurement triage metadata")
        for flag in (self.same_net, self.own_pad_entry, self.trace_entirely_on_land):
            if flag is not None and not isinstance(flag, bool):
                raise ValueError("Invalid mask measurement triage metadata")
        if self.within_own_pad_failed_condition is not None and (
            isinstance(self.within_own_pad_failed_condition, bool)
            or not isinstance(self.within_own_pad_failed_condition, int)
            or not 1 <= self.within_own_pad_failed_condition <= 5
        ):
            raise ValueError("Invalid mask measurement triage metadata")
        if (self.trace_entirely_on_land is False) != (
            self.outside_land_trace_clearance_mm is not None
        ):
            raise ValueError("Inconsistent outside-land trace clearance")
        for extra in (
            self.exposed_beyond_owner_mm2,
            self.beside_owner_excess_mm2,
            self.outside_land_trace_clearance_mm,
        ):
            if extra is not None and (
                isinstance(extra, bool)
                or not isinstance(extra, (int, float))
                or not math.isfinite(extra)
                or extra < 0
            ):
                raise ValueError("Invalid mask measurement units/value")
        if self.pour_spokes is not None and (
            isinstance(self.pour_spokes, bool)
            or not isinstance(self.pour_spokes, int)
            or self.pour_spokes < 0
        ):
            raise ValueError("Invalid mask measurement units/value")
        for extra in (self.pour_relief_gap_mm, self.pour_spoke_width_mm):
            if extra is not None and (
                isinstance(extra, bool)
                or not isinstance(extra, (int, float))
                or not math.isfinite(extra)
                or extra < 0
            ):
                raise ValueError("Invalid mask measurement units/value")

    def to_dict(self):
        return asdict(self)


@dataclass
class MaskCopperAssessment:
    coverage: str = "not_run"
    reasons: list[str] = field(default_factory=list)
    policy: MaskCopperPolicy | None = None
    binding: MaskSourceBinding | None = None
    measurements: list[MaskCopperMeasurement] = field(default_factory=list)
    intent_audit: list[dict[str, Any]] = field(default_factory=list)
    geometry_provenance: dict[str, Any] = field(default_factory=dict)
    evaluated_pairs: int = 0
    aperture_inventory: dict[str, list[dict[str, Any]]] | None = None

    def __post_init__(self):
        if self.coverage not in ("complete", "incomplete", "not_run"):
            raise ValueError("Unknown mask-to-copper coverage status")

    @property
    def remediation(self) -> str | None:
        """What to configure so this assessment can run, when it could not (issue #8949).

        ``None`` for a ``complete`` assessment.  Sourced here so the hint
        travels with the assessment instead of living in CLI formatting --
        and deliberately a property, not a serialized field: ``to_dict()``
        ships the JSON report and its ``schema`` is round-trip validated,
        so a new key there would force a ``kct.mask-copper-assessment.v1``
        -> ``v2`` bump.  Machine consumers already read ``coverage``.
        """
        if self.coverage == "complete":
            return None
        if any(
            "[Errno 28]" in reason or "no space left on device" in reason.lower()
            for reason in self.reasons
        ):
            return (
                "free space on the temporary filesystem or set TMPDIR to a writable "
                "directory with enough space, then re-run the mask assessment"
            )
        return (
            "run the mask assessment on a qualified KiCad build "
            "(native interpreter): set KCT_KICAD_DOCKER=1 to use the pinned "
            "image, or install a qualified kicad-cli, then re-run"
        )

    @property
    def passed(self):
        return (
            not self.reasons
            and self.policy is not None
            and self.binding is not None
            and self.coverage == "complete"
            and not any(m.disposition in ("violation", "uncertain") for m in self.measurements)
        )

    @classmethod
    def from_dict(cls, data):
        if data.get("schema") != "kct.mask-copper-assessment.v1":
            raise ValueError("Unknown mask assessment schema")
        summary = data.get("nominal_exposure", {})
        inventory = {
            side: face["openings"]
            for side, face in summary.get("faces", {}).items()
            if face["openings"] is not None
        }
        return cls(
            aperture_inventory=None
            if summary.get("status", "inventory_unavailable") == "inventory_unavailable"
            else inventory,
            coverage=data["coverage"],
            reasons=list(data["reasons"]),
            policy=MaskCopperPolicy(**data["policy"]) if data["policy"] else None,
            binding=MaskSourceBinding(**data["binding"]) if data["binding"] else None,
            measurements=[
                MaskCopperMeasurement(
                    **{
                        **m,
                        "opening_uuids": tuple(m["opening_uuids"]),
                        "location_mm": tuple(m["location_mm"]),
                        "owner_nets": tuple(m.get("owner_nets", ())),
                    }
                )
                for m in data["measurements"]
            ],
            intent_audit=list(data["intent_audit"]),
            geometry_provenance=dict(data["geometry_provenance"]),
            evaluated_pairs=data["evaluated_pairs"],
        )

    def to_dict(self):
        return {
            "schema": "kct.mask-copper-assessment.v1",
            "coverage": self.coverage,
            "passed": self.passed,
            "reasons": list(self.reasons),
            "policy": self.policy.to_dict() if self.policy else None,
            "binding": self.binding.to_dict() if self.binding else None,
            "measurements": [m.to_dict() for m in self.measurements],
            "intent_audit": self.intent_audit,
            "geometry_provenance": committed_geometry_provenance(self.geometry_provenance),
            "evaluated_pairs": self.evaluated_pairs,
            "nominal_exposure": nominal_exposure(self),
        }


def _wkt_digest(wkt_text):
    """Provenance record standing in for one raw WKT string in committed evidence.

    Issue #9575: the raw polygon text made a poured board's assessment tens of
    megabytes per file. The digest keeps each layer's payload identifiable and
    tamper-evident without shipping it; the raw geometry stays in memory, where
    the assessment's own tests and any further measurement read it.
    """
    import hashlib

    payload = wkt_text.encode("utf-8")
    return {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}


def _digested_wkt_entry(entry):
    """One ``layers_wkt``-bearing provenance mapping, digests in the WKT's place.

    Passes through anything that does not carry a ``layers_wkt`` map, and keeps
    non-string layer values (an already-digested record) as they are, so
    serializing a reloaded assessment changes nothing.
    """
    if not isinstance(entry, dict) or not isinstance(entry.get("layers_wkt"), dict):
        return entry
    return {
        **entry,
        "layers_wkt": {
            layer: _wkt_digest(text) if isinstance(text, str) else text
            for layer, text in entry["layers_wkt"].items()
        },
    }


def committed_geometry_provenance(provenance):
    """``geometry_provenance`` as ``MaskCopperAssessment.to_dict`` ships it (#9575).

    Every ``layers_wkt`` map -- export-level, per ``source_geometries`` entry
    and per ``source_objects`` entry -- is replaced by per-layer
    ``_wkt_digest`` records. The in-memory dict is copied, never mutated, and
    every other key (``features``, ``gerber_sha256``, ``objects``, ...) is
    carried as-is.
    """
    committed = dict(provenance)
    export = provenance.get("export")
    if isinstance(export, dict):
        export = _digested_wkt_entry(dict(export))
        if isinstance(export.get("source_geometries"), dict):
            export["source_geometries"] = {
                key: _digested_wkt_entry(value)
                for key, value in export["source_geometries"].items()
            }
        committed["export"] = export
    if isinstance(provenance.get("source_objects"), dict):
        committed["source_objects"] = {
            identity: _digested_wkt_entry(value)
            for identity, value in provenance["source_objects"].items()
        }
    return committed


def source_binding(geometry):
    """Stable identity of immutable inputs and geometry-affecting native policy."""
    import hashlib
    import json

    exported = geometry.exported
    profile = {k: v for k, v in exported.export_identity.items() if k not in ("stdout", "stderr")}
    profile["native_version"] = exported.native_version
    profile["object_reader"] = {
        k: v for k, v in geometry.provenance.items() if k not in ("objects_sha256",)
    }
    return MaskSourceBinding(
        exported.source_sha256,
        exported.project_sha256,
        exported.rules_sha256,
        hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest(),
    )


def _conductor_endpoints(copper):
    """The two farthest-apart boundary points of a track conductor's copper.

    A stroked track plots as a rounded capsule, so this pair is the track's
    endpoint caps: the source segment's endpoints themselves are not carried
    by the object geometry. O(n²) over the few boundary vertices; callers
    cache per conductor. ``None`` for a degenerate (single-point) shape.
    """
    from shapely.geometry import MultiPoint  # type: ignore[import-untyped]

    polygons = list(copper.geoms) if copper.geom_type == "MultiPolygon" else [copper]
    points = [tuple(p) for polygon in polygons for p in polygon.exterior.coords]
    if len(points) < 2:
        return None
    best_pair = (points[0], points[1])
    best_square = -1.0
    for position, first in enumerate(points):
        for second in points[position + 1 :]:
            square = (first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2
            if square > best_square:
                best_square = square
                best_pair = (first, second)
    return MultiPoint(best_pair)


#: Owner pad shapes whose plotted opening the within-own-pad class has been
#: checked against (issue #8858); also the pour-thermal class's gate
#: (``_own_pour_thermal``, which #9750 leaves on this plain tuple). Custom,
#: padstack and chamfered pads, and any shape not listed, keep their measured
#: verdict on this tuple.
_WITHIN_OWN_PAD_OWNER_KINDS = ("pad:rect", "pad:roundrect", "pad:circle", "pad:oval")

#: Owner kinds the within-own-pad entry class additionally admits (issue
#: #9750): stock custom pads such as the SOT-89 tab, whose conditions 2-4 run
#: against the pad's real copper outline. Suffixed kinds (padstack, chamfer)
#: stay out, so a bare ``pad:custom`` never widens the pour tuple above.
_WITHIN_OWN_PAD_ENTRY_OWNER_KINDS = _WITHIN_OWN_PAD_OWNER_KINDS + ("pad:custom",)

#: One straight track crossing the pad edge at 45 degrees or steeper puts at
#: most sqrt(2) x width x clearance of copper under mask in the band beside the
#: opening (exactly width x clearance when perpendicular). 1.45 = sqrt(2) plus
#: 2.5 % for the polygonal approximation of the capsule and the pad outline.
_ENTRY_CROSSING_FACTOR = 1.45

#: Areas at or below this are numerical zero (mm²), not a tolerance.
_AREA_EPSILON_MM2 = 1e-9


#: Declared (authored) widths agree at board-coordinate precision: KiCad stores
#: coordinates and widths in nanometres, so 1e-6 mm. The construction budget is
#: a polygon-approximation allowance, never a licence to treat 0.20 mm and
#: 0.21 mm tracks as one width.
_AUTHORED_WIDTH_TOLERANCE_MM = 1e-6

#: An authored end within this of an opening's boundary is *on* it (mm): the
#: same nanometre grid, so an end 1 µm inside is strictly inside.
_BOUNDARY_BAND_MM = 1e-6

#: Sine of the largest angle between a track's centreline and a boundary edge
#: that still reads as the track running along that edge. A plotted circle or
#: arc is a chain of chords (0.7 degrees off the tangent at ``quad_segs=64``,
#: Gerber arc facets 1 to 3 degrees); a 45 degree escape is far above it.
_TANGENT_SIN = math.sin(math.radians(5.0))


def _boundary_lines(boundary):
    """The ``LineString`` pieces of an opening's boundary."""
    if boundary.geom_type in ("LineString", "LinearRing"):
        yield boundary
    elif hasattr(boundary, "geoms"):
        for part in boundary.geoms:
            yield from _boundary_lines(part)


def _runs_along_incident_edge(boundary, point, dx, dy):
    """Whether the heading ``(dx, dy)`` at *point* of *boundary* runs along it.

    True when the heading is parallel to a non-degenerate boundary segment
    within ``_BOUNDARY_BAND_MM`` of *point*, within the ``_TANGENT_SIN``
    angle. A degenerate heading (a zero-length segment) has no direction to
    run along anything and reads ``False``.
    """
    px, py = point.x, point.y
    norm = math.hypot(dx, dy)
    if norm == 0.0:
        return False
    for line in _boundary_lines(boundary):
        coords = list(line.coords)
        for (ux, uy), (vx, vy) in pairwise(coords):
            ex, ey = vx - ux, vy - uy
            edge_norm = math.hypot(ex, ey)
            if edge_norm == 0.0:
                continue
            wx, wy = px - ux, py - uy
            t = min(1.0, max(0.0, (wx * ex + wy * ey) / (edge_norm * edge_norm)))
            if math.hypot(px - (ux + t * ex), py - (uy + t * ey)) > _BOUNDARY_BAND_MM:
                continue
            if abs(dx * ey - dy * ex) <= _TANGENT_SIN * norm * edge_norm:
                return True
    return False


def _segment_own_pad_entry(opening, endpoints_mm):
    """Whether a straight segment's authored ends make it an own-pad entry.

    The closed-set rule stands (issue #11038): an end in or on the opening
    counts, an end outside it does not, and an end strictly inside the
    opening is an entry. An end on the boundary (within ``_BOUNDARY_BAND_MM``
    of it) is an entry unless the segment's centreline runs along the edge it
    sits on (issue #11048): a leg that hugs its own pad's edge skims the
    opening without crossing into it, so it is a pass-through. Both #9939
    repairs act on an end on the edge and need opposite labels -- an escape
    stopped on the edge meets it at an angle and keeps the entry label that
    carries it on into the pad, while the hugging elbow leg reads
    pass-through, the only finding the mirror elbow flip is offered to.
    """
    from shapely.geometry import Point

    (ax, ay), (bx, by) = endpoints_mm
    boundary = opening.boundary
    on_boundary = []
    for x, y in ((ax, ay), (bx, by)):
        point = Point(x, y)
        if not opening.intersects(point):
            continue
        if boundary.distance(point) > _BOUNDARY_BAND_MM:
            return True
        on_boundary.append(point)
    dx, dy = bx - ax, by - ay
    return any(not _runs_along_incident_edge(boundary, p, dx, dy) for p in on_boundary)


def _tracks_at(conductors, index, net, point, tolerance):
    """Same-net tracks and vias whose copper reaches *point* on this layer.

    Every segment, arc or via of the net whose copper lies within *tolerance*
    of the joint counts -- one ending there, one starting there, or one
    passing through it -- so a branch is seen however it was authored or
    split. Each entry is ``(identity, item, copper)``.
    """
    from shapely.geometry import LineString, Point, box

    x, y = point
    probe = Point(point)
    found = []
    for position in index.query(box(x - tolerance, y - tolerance, x + tolerance, y + tolerance)):
        identity, item, copper = conductors[position]
        if item.get("net") != net or item["kind"] not in ("segment", "arc", "via"):
            continue
        ends = item.get("endpoints_mm")
        if item["kind"] == "segment" and ends:
            # A straight track's end cap is not a branch: measure its authored
            # centreline, so a neighbour ending a cap-radius away is not "at" the joint.
            reaches = LineString([tuple(e) for e in ends]).distance(probe) <= tolerance
        else:
            reaches = copper.distance(probe) <= tolerance
        if reaches:
            found.append((identity, item, copper))
    return found


def _collinear_step(current, joint, outer, heading, norm, width, joined, tol, opening, band_reach):
    """``(identity, item, copper, far end)`` of the collinear piece at *joint* that continues the entry.

    *current* must be among the tracks and vias at the joint. Of the rest,
    exactly one must be a straight segment with an authored end there, of the
    same declared width, lying on the line through *outer* along *heading*
    within *tol* and running forward of the joint: the continuation. Every
    other conductor there -- a sense tap, an arc, a via -- must lie strictly
    outside the opening's checked mask band, ``opening.distance(copper) >
    band_reach`` with ``band_reach = outer_limit + u`` the reach the opening is
    measured against, so the fork adds no copper anywhere the rule looks
    (issue #11459). A branch that reaches the band, two collinear forwards or
    an empty opening give ``None``.
    """
    if current not in (entry[0] for entry in joined):
        return None
    others = [entry for entry in joined if entry[0] != current]
    candidates = []
    for following_identity, following, copper in others:
        if following["kind"] != "segment" or not following.get("endpoints_mm"):
            continue
        ends = following["endpoints_mm"]
        if not any(math.hypot(e[0] - joint[0], e[1] - joint[1]) <= tol for e in ends):
            continue
        far = max(ends, key=lambda e: (e[0] - joint[0]) ** 2 + (e[1] - joint[1]) ** 2)
        off_line = abs(heading[0] * (far[1] - outer[1]) - heading[1] * (far[0] - outer[0]))
        if (
            abs((following.get("width_mm") or 0.0) - width) > _AUTHORED_WIDTH_TOLERANCE_MM
            or off_line > tol * norm
            or (far[0] - joint[0]) * heading[0] + (far[1] - joint[1]) * heading[1] <= 0
        ):
            continue
        candidates.append((following_identity, following, copper, far))
    if len(candidates) != 1:
        return None
    step = candidates[0]
    for identity, _, branch_copper in others:
        if identity != step[0] and (
            opening.is_empty or opening.distance(branch_copper) <= band_reach
        ):
            return None
    return step


def _continuation_end(identity, item, core, conductors, index, tolerance, opening, band_reach):
    """``(outer end, inside end, chain copper)`` when the authored continuation reaches the pad.

    The walk of issue #10645. From each end of the straight segment in turn,
    the joint is followed to the other same-net straight segment ending there
    -- which must be of the same declared width, lie on the segment's own line
    within *tolerance* and run forward of the joint, never back, and must be
    the one collinear forward piece there. Any other track, arc or via at the
    joint (counting any that pass through it) is a branch, and stops the walk
    unless its copper lies strictly outside the opening's checked mask band,
    ``opening.distance(copper) > band_reach`` (issue #11459): a sense tap
    routed away from the pad changes nothing the rule measures, a branch that
    reaches the band does. After entering ``core`` (the pad shrunk by the
    construction budget), the run must stay inside and end at a joint touched
    only by its final piece. Each step moves forward along the line and visits
    a new segment. The chain copper is the union of all visited pieces, never
    of a branch. Return ``None`` without a proven inside end.
    """
    from shapely.geometry import Point
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    ends = item["endpoints_mm"]
    width = item["width_mm"]
    net = item["net"]
    for joint_index, first in enumerate(ends):
        outer = ends[1 - joint_index]
        heading = (first[0] - outer[0], first[1] - outer[1])
        norm = math.hypot(*heading)
        if not norm:
            return None
        joint, current, visited = first, identity, {identity}
        pieces = [next(c for i, _, c in conductors if i == identity)]
        inside = False
        while True:
            joined = _tracks_at(conductors, index, net, joint, tolerance)
            if inside and len(joined) == 1 and joined[0][0] == current:
                return (outer, joint, unary_union(pieces))
            step = _collinear_step(
                current, joint, outer, heading, norm, width, joined, tolerance, opening, band_reach
            )
            if step is None or step[0] in visited:
                break
            following_identity, _, copper, far = step
            far_inside = core.contains(Point(far))
            if inside and not far_inside:
                break
            pieces.append(copper)
            visited.add(following_identity)
            current, joint, inside = following_identity, far, far_inside
    return None


def _entry_item(
    identity,
    item,
    owner_copper,
    conductors,
    index,
    uncertainty,
    entry_check=None,
    *,
    opening,
    band_reach,
):
    """The conductor as the within-own-pad class reads its authored ends (issue #10645).

    A straight segment with an authored end strictly inside the pad is
    returned as it is. One with none -- the outer piece of a straight entry
    the author split exactly on the pad edge -- is read through its *authored
    continuation* (``_continuation_end``): when that chain reaches an authored
    end strictly inside the pad, the result is the segment with its ends
    replaced by ``(outer end, inside end)``, so the one-crossing allowance
    applies as it would to the unsplit entry while ``_within_own_pad`` still
    measures the piece's own copper. The allowance is granted only when the
    equivalent continuous entry -- the chain's joined copper, read through
    ``entry_check(item, chain_copper)`` -- earns it itself, so a split never
    clears what the unsplit track would keep. No chain, and the segment is
    returned unchanged and keeps its measured verdict; so is every other
    conductor kind. The joint and collinearity tolerance is the construction
    budget ``u``: a gap or bend past it is not one straight entry.

    A fork outside the pad does not break the chain when the main entry is
    still the one collinear forward piece and every side branch lies strictly
    outside ``opening``'s checked mask band (``opening.distance(copper) >
    band_reach``, the reach the opening is measured against): such a tap adds
    no copper the rule measures, so the entry keeps its unsplit assessment
    (issue #11459). A branch that reaches the band stops the walk, and the
    branch's copper is never part of the chain the entry is checked through.
    """
    from shapely.geometry import Point

    if item["kind"] != "segment" or not item.get("width_mm") or not item.get("endpoints_mm"):
        return item
    core = owner_copper.buffer(-uncertainty)
    if any(core.contains(Point(p)) for p in item["endpoints_mm"]):
        return item
    reached = _continuation_end(
        identity, item, core, conductors, index, uncertainty, opening, band_reach
    )
    if reached is None:
        return item
    outer, inside, chain_copper = reached
    merged = {**item, "endpoints_mm": (outer, inside)}
    if entry_check is not None and not entry_check(merged, chain_copper):
        return item
    return merged


def _within_own_pad(opening, copper, owner_copper, owner, item, margin, clearance, uncertainty):
    """``(qualifies, beside_excess_mm2, failed_condition)`` for the within-own-pad class.

    A same-net conductor qualifies only when **what it does** is a clean entry
    into its own pad. Every condition is required:

    1. The owner is a plain pad shape or a custom pad
       (``_WITHIN_OWN_PAD_ENTRY_OWNER_KINDS``) with a non-negative mask
       margin. Solder-mask-defined, padstack and chamfered openings fail
       closed; a custom pad's remaining conditions run against its real
       copper outline (issue #9750).
    2. Direct connection: the conductor's copper and the pad's copper overlap
       beyond the construction budget ``u`` (both shrunk by ``u``).
    3. Nothing exposed beyond the pad: ``opening ∩ copper − pad.buffer(u)`` is
       empty. ``u`` is tolerated once and only once, so any copper crossing an
       expansion ring wider than ``u`` keeps its verdict.
    4. Nothing beside the pad beyond a clean entry. The band copper is
       ``B = (copper − opening.buffer(u)) ∩ opening.buffer(clearance + u)``,
       the conductor's copper under mask within the danger clearance of the
       opening. Its allowance ``A`` is zero, except for a straight segment
       with at least one authored endpoint strictly inside the pad: one entry
       crossing, ``A = 1.45 × width × clearance`` (the other end may exit, sit
       on the edge or be inside too), or, when that copper covers the whole
       perimeter band (a bar wider than the pad), the band itself,
       ``A = area(opening.buffer(clearance + u) − opening.buffer(u))`` -- the
       copper left under mask beside the opening is then the pad's own
       perimeter, not a second trace, so round and square pads agree by
       construction (issue #9750).
       The finding qualifies only if ``B − A`` (returned as the excess) is
       numerically zero. So a track that straddles, runs along or passes
       through the pad, an entry shallower than about 45 degrees, a via or
       pour with ring copper beside the pad, and arcs all keep their verdict.
       ``endpoints_mm`` are the entry's authored ends as the caller reads
       them: the segment's own, or -- for the outer piece of an entry split on
       the pad edge -- its outer end and the inside end its unbranched
       collinear continuation reaches (``_entry_item``, issue #10645). ``B`` is
       always the piece's own copper, whichever ends are passed.
    5. For a via, its authored drill lies wholly outside the opening.

    ``owner_copper`` is the copper of the land the opening belongs to, as the
    caller resolves it: the owner pad's own, the unique land beneath a
    separate mask-only aperture (``_separate_mask_land``), or the terminal's
    pads together (``_compound_land_copper``). The entry tests are the same
    for each.

    ``failed_condition`` is the docstring number (1-5) of the first condition
    that failed, or ``None`` when the conductor qualifies (issue #9305: the
    measurement records it so a report names the test that kept the verdict).
    It names why the downgrade to ``within_own_pad`` was missed, not the
    finding's final disposition: a later classification may still take over,
    e.g. a spoke-connected own pour fails condition 4 yet reads
    ``own_pour_thermal`` at info.
    """
    if owner["kind"] not in _WITHIN_OWN_PAD_ENTRY_OWNER_KINDS or margin < 0:
        return False, None, 1
    if owner_copper.buffer(-uncertainty).intersection(copper.buffer(-uncertainty)).area <= 0:
        return False, None, 2
    if (
        opening.intersection(copper).difference(owner_copper.buffer(uncertainty)).area
        > _AREA_EPSILON_MM2
    ):
        return False, None, 3
    band = (
        copper.difference(opening.buffer(uncertainty))
        .intersection(opening.buffer(clearance + uncertainty))
        .area
    )
    allowance = 0.0
    if item["kind"] == "segment":
        from shapely.geometry import Point

        width = item.get("width_mm")
        ends = item.get("endpoints_mm")
        if not width or not ends:
            return False, None, 4
        core = owner_copper.buffer(-uncertainty)
        if not any(core.contains(Point(p)) for p in ends):
            # Pass-through, straddle or along-edge copper: not an entry.
            return False, max(0.0, band), 4
        # At least one authored end is strictly inside the pad. The budget is
        # one entry crossing whether the other end exits, lies on the edge or
        # is also inside, so an end cap poking a hair past the edge never
        # scores worse than a full exit (issue #9261). B is still measured
        # from the real copper, so the excess check keeps gating.
        allowance = _ENTRY_CROSSING_FACTOR * width * clearance
        ring = opening.buffer(clearance + uncertainty).difference(opening.buffer(uncertainty))
        if ring.difference(copper).area <= _AREA_EPSILON_MM2:
            # A bar wider than the pad covers the whole perimeter band, so
            # the copper it leaves under mask beside the opening is the pad's
            # own perimeter band, not a second trace: allow the band itself
            # (issue #9750). Round and square pads then agree by construction,
            # and a narrower track keeps the one-crossing budget above.
            allowance = ring.area
    excess = max(0.0, band - allowance)
    if excess > _AREA_EPSILON_MM2:
        return False, excess, 4
    if item["kind"] == "via":
        drill = item.get("drill_mm")
        if drill is None or drill <= 0:
            return False, excess, 5
        if opening.distance(copper.centroid) < drill / 2 + uncertainty:
            return False, excess, 5
    return True, excess, None


def clean_own_pad_entry(
    opening,
    copper,
    owner_copper,
    owner_kind: str,
    width_mm: float,
    endpoints,
    *,
    clearance_mm: float,
    uncertainty_mm: float,
    margin_mm: float = 0.0,
) -> bool:
    """Whether a straight track is one clean entry into its own pad.

    The within-own-pad class asked about copper that is not on a board yet
    (issue #9939): a repairer judging a leg it may draw.  ``opening`` is the
    pad's modelled mask opening, ``owner_copper`` the pad's copper and
    ``owner_kind`` its kind (``pad:roundrect`` ...); ``endpoints`` are the
    track's authored ends.  The caller supplies the policy clearance, the pad's
    mask margin and the uncertainty it modelled the opening to.
    """
    item = {"kind": "segment", "width_mm": width_mm, "endpoints_mm": tuple(endpoints)}
    return bool(
        _within_own_pad(
            opening,
            copper,
            owner_copper,
            {"kind": owner_kind},
            item,
            margin_mm,
            clearance_mm,
            uncertainty_mm,
        )[0]
    )


@dataclass(frozen=True)
class LandPad:
    """One pad as :func:`resolve_mask_land` reads it (issue #10784).

    ``identity`` names the pad for its caller; ``footprint`` is the key its
    inventory gives the owning footprint (a UUID, a component id -- anything
    the pads of one footprint share); ``terminal`` the pad's number or
    ``None`` when it has none. ``copper`` is its copper on the judged copper
    layer and ``mask`` its material on the judged mask side, ``None`` when it
    has none there. ``layers`` are its authored layers and ``copper_authored``
    whether it is on any copper layer at all, inner layers and native copper
    polygons included.
    """

    identity: Any
    kind: str
    footprint: str
    terminal: str | None
    net: str
    copper: Any
    mask: Any
    layers: tuple[str, ...]
    copper_authored: bool


def resolve_mask_land(
    owner: LandPad, opening, pads: Sequence[LandPad]
) -> tuple[Any, LandPad | None]:
    """``(copper, land)`` the own-land classes judge a pad's ``opening`` against.

    A footprint can describe one terminal as a separate, unnumbered mask-only
    aperture over a numbered land (issue #10323), or as a copper-only pad with
    a second pad of the same number -- copper and mask -- inside it (issue
    #10758). Both are one land with one opening, and ``mask_to_copper`` judges
    a same-net conductor against that land. This is the one reading of it for
    the checker and for any caller holding the footprint's pads:
    :func:`clean_own_pad_entry` is only as right as the ``owner_copper`` its
    caller passes, so a caller whose pad inventory says the opening sits on a
    larger land passes the copper returned here.

    ``owner`` is the pad whose opening it is and ``pads`` the pads that may be
    that land -- the footprint's pads, or those near the opening. A pad of
    another footprint, one that touches neither the owner's mask shape nor the
    opening, and the owner itself are not considered. Returns ``owner.copper``
    and ``None`` whenever the opening is not exactly one land's: the owner
    has no footprint or no mask there, it is not a pad, or the assembly is
    ambiguous -- a second pad touching the opening, an overhang, a pad of
    another number or net, or a candidate with an opening of its own. The
    caller then keeps the owner's own copper, as the checker keeps its
    measured verdict. For a separate aperture that is ``None``: it has no
    copper of its own.
    """
    from shapely.ops import unary_union

    if opening.is_empty or not owner.footprint or not owner.kind.startswith("pad:"):
        return owner.copper, None
    if owner.mask is None:
        return owner.copper, None
    if not owner.terminal and not owner.net:
        # The worker only emits outer-layer copper polygons. Inner copper and
        # wildcard copper memberships are recorded in the authored layer list.
        if not owner.layers or owner.copper_authored or owner.copper is not None:
            return owner.copper, None
        land = None
        for pad in pads:
            if (
                not pad.kind.startswith("pad:")
                or pad.footprint != owner.footprint
                or pad.copper is None
            ):
                continue
            if not pad.copper.intersects(owner.mask) and not pad.copper.intersects(opening):
                continue
            # A second touching pad, an overhang, or an unidentified land makes
            # the assembly's intended electrical owner ambiguous.
            if (
                land is not None
                or not pad.terminal
                or not pad.net
                or not pad.copper.covers(owner.mask)
                or not pad.copper.covers(opening)
            ):
                return owner.copper, None
            land = pad
        return (land.copper if land is not None else None), land
    if owner.copper is None or not owner.terminal or not owner.net:
        return owner.copper, None
    containing = None
    land = None
    for pad in pads:
        if (
            pad.identity == owner.identity
            or not pad.kind.startswith("pad:")
            or pad.footprint != owner.footprint
            or pad.copper is None
        ):
            continue
        if not pad.copper.intersects(owner.mask) and not pad.copper.intersects(opening):
            continue
        if (
            containing is not None
            or pad.terminal != owner.terminal
            or pad.net != owner.net
            or pad.mask is not None
            or not pad.copper.covers(owner.mask)
            or not pad.copper.covers(opening)
        ):
            return owner.copper, None
        containing = pad.copper
        land = pad
    if containing is None:
        return owner.copper, None
    return unary_union([owner.copper, containing]), land


def _land_pad(identity, item, side, layer):
    """One attributed object as :func:`resolve_mask_land` reads it on ``side``/``layer``."""
    copper = item["layers_geometry"].get(layer)
    mask = item["layers_geometry"].get(side)
    authored = item.get("layers") or ()
    return LandPad(
        identity,
        item["kind"],
        item.get("parent_uuid") or "",
        item.get("pad_ref"),
        item.get("net") or "",
        None if copper is None or copper.is_empty else copper,
        None if mask is None or mask.is_empty else mask,
        tuple(authored),
        any(name.endswith(".Cu") for name in authored)
        or any(name.endswith(".Cu") for name in item["layers_geometry"]),
    )


def _separate_mask_land(owner, side, opening, candidates, conductors):
    """Resolve a technical mask pad to the single numbered land beneath it."""
    items = {identity: item for identity, item, _ in (conductors[p] for p in candidates)}
    _, land = resolve_mask_land(
        _land_pad(None, owner, side, side.replace(".Mask", ".Cu")),
        opening,
        [
            _land_pad(identity, item, side, side.replace(".Mask", ".Cu"))
            for identity, item in items.items()
        ],
    )
    return items[land.identity] if land is not None else None


def _compound_land_copper(owner, owner_identity, side, layer, opening, candidates, conductors):
    """The copper of a pad's opening that the own-land classes judge against.

    Issue #10758. A footprint can describe one terminal as a copper-only pad
    with a second pad of the same number -- copper and mask -- inside it. Its
    films are those of the separate aperture above: one land, one opening. Read
    against the inner pad's copper alone, a track ending on the land under mask
    short of the opening fails condition 2 of ``_within_own_pad`` and stays an
    error where the separate aperture reads ``within_own_pad``, so the
    footprint's description alone decided the verdict.

    Returns ``(copper, land_item)``: ``land_item`` is the enclosing pad (or
    ``None`` when the opening keeps its own pad's copper). Callers judge shape
    eligibility and the foreign-pad guard against it, as for a separate aperture.
    """
    items = {identity: item for identity, item, _ in (conductors[p] for p in candidates)}
    copper, land = resolve_mask_land(
        _land_pad(owner_identity, owner, side, layer),
        opening,
        [_land_pad(identity, item, side, layer) for identity, item in items.items()],
    )
    return copper, (items[land.identity] if land is not None else None)


def _same_footprint_pads(owner_items, item) -> bool:
    """True when the conductor and every opening owner are pads of one footprint.

    Issue #9420.  The footprint is the object's ``parent_uuid``; an empty one
    (no identifiable footprint) never qualifies.  Every owner and the conductor
    must carry one identical non-empty net (not merely overlap in nets).
    """
    footprint = item.get("parent_uuid")
    net = item.get("net")
    return bool(
        footprint
        and net
        and str(item.get("kind", "")).startswith("pad:")
        and owner_items
        and all(
            str(o.get("kind", "")).startswith("pad:")
            and o.get("parent_uuid") == footprint
            and o.get("net") == net
            for o in owner_items
        )
    )


@dataclass
class ReinforceRun:
    """One ``<board>.reinforcement.json`` record resolved for attribution (#9315).

    Sidecar coordinates are sheet-absolute and the native object inventory
    reads the same file frame, so the record's anchors and net attribute
    openings directly. ``confirmed_anchors`` are the recorded anchors a
    same-net hole really stands on (copper within the strip tolerance of
    the point): a stale record, or one naming another net's anchor, cannot
    claim the openings there. ``anchors`` itself stays complete for the
    conductor tests. A run claims openings only through mask continuity
    with those confirmed anchors -- never through the net alone, so an
    unrelated ``gr_line`` opening over the same net elsewhere on the board
    attributes to nothing (#9315).

    :func:`reinforcement_run_records` builds the runs unconfirmed; the mask
    assessment confirms them against the native object inventory
    (:func:`_reinforce_runs`) and the Gerber-archive measurement against the
    plotted X2 copper (``export.reinforcement_clearance``, #10422).
    """

    label: str
    net: str
    layer: str
    mask_side: str
    anchors: tuple[tuple[float, float], ...]
    confirmed_anchors: tuple[tuple[float, float], ...]
    wire_gauge_awg: int | None = None


def _reinforce_run_label(record: dict[str, Any]) -> str:
    """Human name for a wire record: its current path, else its leg endpoints."""
    path = record.get("path")
    if isinstance(path, str) and path.strip():
        return path
    paths = record.get("paths")
    if isinstance(paths, list):
        names = [p for p in paths if isinstance(p, str) and p.strip()]
        if names:
            return names[0]
    net = record.get("net")
    if not isinstance(net, str):
        net = "?"
    start, end = record.get("leg_start"), record.get("leg_end")
    if isinstance(start, dict) and isinstance(end, dict):
        try:
            return f"{net} leg ({start['x']:.2f},{start['y']:.2f})-({end['x']:.2f},{end['y']:.2f})"
        except (TypeError, KeyError, ValueError):
            pass
    return net


def reinforcement_run_records(wires: Any) -> list[ReinforceRun]:
    """Sidecar wire records as runs, not yet confirmed against any copper (#10422).

    A record needs a net, at least one anchor and an outer copper layer (an
    inner layer has no strip to attribute). Malformed records are skipped,
    never fail the assessment (#8886 resolves the same records for
    ``reinforcement_incomplete``; this is the mask side of that split).
    """
    from kicad_tools.pcb.reinforce import MASK_LAYER_FOR_COPPER

    runs: list[ReinforceRun] = []
    for record in wires or ():
        if not isinstance(record, dict):
            continue
        net = record.get("net")
        layer = record.get("layer")
        anchors = []
        for anchor in record.get("anchors") or []:
            try:
                anchors.append((float(anchor["x"]), float(anchor["y"])))
            except (TypeError, KeyError, ValueError):
                continue
        if not isinstance(net, str) or not net or not isinstance(layer, str):
            continue
        mask_side = MASK_LAYER_FOR_COPPER.get(layer)
        if mask_side is None or not anchors:
            continue
        runs.append(
            ReinforceRun(
                label=_reinforce_run_label(record),
                net=net,
                layer=layer,
                mask_side=mask_side,
                anchors=tuple(anchors),
                confirmed_anchors=(),
                wire_gauge_awg=_record_awg(record),
            )
        )
    return runs


def _reinforce_runs(objects: dict[str, Any], wires: Any) -> list[ReinforceRun]:
    """Resolve wire records against the native inventory; empty when unusable.

    Each run's confirmed anchors are its recorded anchors that same-net copper
    really stands on, within the strip tolerance (Issue #9315).
    """
    from shapely.geometry import Point
    from shapely.ops import unary_union

    from .rules.reinforcement_incomplete import MASK_TOLERANCE_MM

    runs = reinforcement_run_records(wires)
    for run in runs:
        net_copper: list[Any] = []
        for item in objects.values():
            if item.get("net") != run.net:
                continue
            copper = item.get("layers_geometry", {}).get(run.layer)
            if copper is None or copper.is_empty:
                continue
            net_copper.append(copper)
        if net_copper:
            union = unary_union(net_copper)
            run.confirmed_anchors = tuple(
                anchor
                for anchor in run.anchors
                if union.distance(Point(anchor)) <= MASK_TOLERANCE_MM
            )
    return runs


# Largest mid-run ``gr_circle`` a run may attribute: the anchor drill for the
# record's gauge plus this much flash on each side (#9444). A bigger circle is
# a board feature, not a wire-end hole, and would excuse unbounded copper.
# The 0.5 mm is a chosen envelope, not a derived size: ``pcb reinforce`` emits
# no circular flash (only ``gr_line`` openings), so mid-run circles are
# hand-drawn board graphics. The nearest producer value is the anchor pad,
# ``anchor_pad_for_drill(anchor_drill_for_awg(awg), min_annular_ring_mm)``
# (drill + 2 x annular ring, sized in ``pcb/reinforce.py``): 1.916 mm for
# 16 AWG at the fallback 0.25 mm ring, so the envelope sits one 0.25 mm ring
# per side above that pad (#9490).
_MID_RUN_CIRCLE_FLASH_MM = 0.5
_CENTRE_EPS_MM = 1e-6


def _record_awg(record):
    awg = record.get("wire_gauge_awg")
    if isinstance(awg, bool) or not isinstance(awg, (int, float)):
        return None
    return int(awg)


def _mid_run_circle_limit_mm(awg):
    """Max diameter of a ``gr_circle`` hole attributable mid-run; ``None`` = never."""
    if awg is None:
        return None
    from kicad_tools.physics.wire_gauge import anchor_drill_for_awg

    try:
        return anchor_drill_for_awg(awg) + 2 * _MID_RUN_CIRCLE_FLASH_MM
    except ValueError:
        return None


def grow_reinforce_chain(
    pieces: list[tuple[Any, Any, Any]], seeds: Any, tolerance: float
) -> list[tuple[Any, Any, Any]]:
    """Grow a strip chain to a fixpoint from ``seeds``; the admitted pieces in order.

    A strip (#8743) is one continuous cutout from anchor to anchor, so a piece
    joins the chain when its ``probe`` lies within ``tolerance`` of a confirmed
    anchor point or of a piece already in the chain, and reaches further
    pieces itself. ``pieces`` are ``(key, material, probe)``: ``material`` is
    what later pieces may attach to, ``probe`` the geometry tested against the
    seeds and the admitted materials -- the convex hull for the native object
    inventory (:func:`_attribute_reinforce_openings`) and the end points of a
    plotted stroke for the Gerber archive (``export.reinforcement_clearance``,
    #10422). An opening merely over the same net's copper elsewhere on the
    board is continuous with nothing and stays out (#9315).
    """
    from shapely.geometry import Point

    anchors = [Point(a) for a in seeds]
    admitted: list[tuple[Any, Any, Any]] = []
    pending = list(pieces)
    while pending:
        remaining = []
        progressed = False
        for piece in pending:
            probe = piece[2]
            near = any(probe.distance(anchor) <= tolerance for anchor in anchors) or any(
                probe.distance(other[1]) <= tolerance for other in admitted
            )
            if near:
                admitted.append(piece)
                progressed = True
            else:
                remaining.append(piece)
        pending = remaining
        if not progressed:
            break
    return admitted


def _attribute_reinforce_openings(runs, openings, objects, uncertainty, far_runs=()):
    """Attribute mask openings of one side to runs; ``(uuid -> run, id -> strip union)``.

    ``runs`` are the runs whose own copper layer is this mask side. ``far_runs``
    are runs on the *opposite* outer layer (#9419): ``pcb reinforce`` opens the
    mask on both sides at each anchor and end hole (the wire tail and its
    fillet exit on the far side), so the far side's anchor flashes and end
    holes belong to the run too. A far run claims only non-strip openings --
    ``gr_line`` strips on its far side belong to whatever run owns that side --
    and still only through its confirmed anchors and net gates.

    An opening belongs to a run when its convex hull lies within the strip
    tolerance of one of the run's *confirmed* anchor points -- the hull, not
    the material, so a ring-shaped end-hole opening that surrounds its
    anchor still matches; the anchor is corroborated by same-net copper
    standing on it, so a record naming another net's anchor (or a stale one)
    claims nothing. A ``gr_line`` strip piece that runs far between the
    anchors belongs to the run through *mask continuity*: the strip (#8743)
    is one continuous cutout from anchor to anchor, so a piece joins the
    run's chain when its hull lies within the strip tolerance of a piece
    already in the chain, seeded by the pieces standing on the confirmed
    anchors. An opening that is merely over the same net's copper elsewhere
    on the board is not continuous with any anchor flash and attributes to
    nothing (#9315). A same-net ``via`` (a layer change) or a ``gr_circle``
    (a hole no wider than the record's anchor drill plus flash) joins the run
    when its centre lies on an admitted strip piece (#9444), on either mask
    side; a hole merely beside the strip does not. The ``via`` branch carries
    no size bound: in a real export a via's mask opening is its pad plus the
    mask expansion -- a small flash -- so the copper it can excuse stays close
    to the strip; only the ``gr_circle`` is capped, because a board graphic
    can be drawn any size (#9490). An anchor-flash ``via`` or ``pad`` must also carry the
    run's net (#9348); board graphics have none to check. Ties between records of one net go
    to the run with the nearest anchor, first recorded winning a tie, so
    attribution is deterministic. ``merged_region`` openings attribute
    through their contributors, which are attributed individually before
    the merge.
    """
    from shapely.geometry import Point
    from shapely.ops import unary_union

    from .rules.reinforcement_incomplete import MASK_TOLERANCE_MM

    tolerance = MASK_TOLERANCE_MM + uncertainty
    claimants = [(run, False) for run in runs] + [(run, True) for run in far_runs]
    candidates: dict[str, list[tuple[ReinforceRun, float]]] = {}
    strip_materials: dict[str, Any] = {}
    # Mid-run candidates (#9444): same-net vias and board-graphic circles whose
    # claim rests on continuity with the run's strip, not on an anchor.
    mid_run: list[tuple[str, Any, str, str]] = []
    for owners, material, kind, *_ in openings:
        if kind == "merged_region" or material is None or material.is_empty:
            continue
        uuid = owners[0]
        if kind == "gr_line":
            strip_materials[uuid] = material
        # Hoisted out of the per-run loop: one hull per opening, not per run.
        hull = material.convex_hull
        # Anchor flashes carry a net (a via, or a pad); board graphics have
        # none to check. Both must match the run's net (#9348).
        owner_net = None
        if kind == "via" or kind.startswith("pad"):
            owner = objects.get(uuid) if len(owners) == 1 else None
            owner_net = (owner.get("net") if owner else "") or ""
        if kind == "gr_circle" or (kind == "via" and len(owners) == 1):
            mid_run.append((uuid, hull, kind, owner_net or ""))
        for run, far in claimants:
            if not run.confirmed_anchors:
                continue
            if far and kind == "gr_line":
                continue
            if (kind == "via" or kind.startswith("pad")) and owner_net != run.net:
                continue
            distance = min(hull.distance(Point(a)) for a in run.confirmed_anchors)
            if distance <= tolerance:
                candidates.setdefault(uuid, []).append((run, distance))

    # Grow each run's strip chain to a fixpoint: a piece whose hull lies
    # within the strip tolerance of a confirmed anchor -- or of an already
    # admitted piece -- joins the chain and reaches further pieces. A far-side
    # run's strip lives on the opposite mask layer, so its chain is grown from
    # the source ``gr_line`` objects there (#9444); it claims no strip piece
    # on this side, only the mid-run holes standing on it below.
    chain_hulls: dict[int, list[Any]] = {}
    for run, far in claimants:
        if not run.confirmed_anchors:
            continue
        if far:
            # The far run's strip lives on the opposite mask layer, so its
            # chain is grown from the source ``gr_line`` objects there.
            chain_pieces = [
                (
                    uuid,
                    item["layers_geometry"][run.mask_side],
                    item["layers_geometry"][run.mask_side].convex_hull,
                )
                for uuid, item in objects.items()
                if item.get("kind") == "gr_line"
                and run.mask_side in item.get("layers_geometry", {})
                and not item["layers_geometry"][run.mask_side].is_empty
            ]
        else:
            chain_pieces = [
                (uuid, material, material.convex_hull) for uuid, material in strip_materials.items()
            ]
        admitted = grow_reinforce_chain(chain_pieces, run.confirmed_anchors, tolerance)
        if not far:
            for uuid, _material, _probe in admitted:
                if not any(r is run for r, _ in candidates.get(uuid, ())):
                    candidates.setdefault(uuid, []).append((run, float("inf")))
        chain_hulls[id(run)] = [material for _uuid, material, _probe in admitted]

    # Mid-run holes (#9444): a same-net layer-change via, or an anchor-size
    # board circle, standing on the run's strip is soldered with the rest of
    # the run. Mask continuity with the admitted strip attributes it, exactly
    # as a strip piece is attributed; an opening elsewhere on the board is
    # continuous with nothing and stays unattributed (#9315).
    for uuid, hull, kind, owner_net in mid_run:
        for run, _far in claimants:
            hulls = chain_hulls.get(id(run))
            if not hulls:
                continue
            if kind == "via" and owner_net != run.net:
                continue
            if kind == "gr_circle":
                limit = _mid_run_circle_limit_mm(run.wire_gauge_awg)
                minx, miny, maxx, maxy = hull.bounds
                if limit is None or max(maxx - minx, maxy - miny) > limit + 2 * _CENTRE_EPS_MM:
                    continue
            if any(r is run for r, _ in candidates.get(uuid, ())):
                continue
            # The hole must stand ON the run: its centre lies in the admitted
            # strip, not merely within tolerance of its edge.
            centre = hull.centroid
            distance = min(other.distance(centre) for other in hulls)
            if distance <= _CENTRE_EPS_MM:
                candidates.setdefault(uuid, []).append((run, distance))

    run_by_uuid: dict[str, ReinforceRun] = {}
    pieces: dict[int, list[Any]] = {}
    for uuid, pairs in candidates.items():
        best = None
        best_distance = None
        for run, distance in pairs:
            if best_distance is None or distance < best_distance:
                best, best_distance = run, distance
        if best is None:
            continue
        run_by_uuid[uuid] = best
        material = strip_materials.get(uuid)
        if material is not None:
            pieces.setdefault(id(best), []).append(material)
    strips = {identity: unary_union(found) for identity, found in pieces.items()}
    return run_by_uuid, strips


def _conductor_on_reinforce_run(
    run, item, copper, opening, strip_union, uncertainty, opening_kind=""
) -> bool:
    """``True`` when the conductor is copper the run exposes on purpose (#9315).

    The run's own track -- the strip lies along it (the opening is covered by
    this segment's copper), or the segment is wholly under the strip union,
    or the segment reaches one of the run's anchors --, its anchor vias, and
    a same-net pad standing on the run (the strip passes over its copper, or
    the pad is itself an anchor) qualify. Since #9419 so does any same-net
    track, via or pad that an anchor flash / end hole of the run exposes
    (``opening_kind`` is not a strip), on either mask side, and any that
    intersects the attributed strip: a tee branch, the adjoining wire's anchor,
    a layer-change via, a wider or doubled segment. Everything else keeps its
    measured verdict: different-net copper, a zone, an arc, and same-net
    copper that neither lies under the strip nor sits at an anchor opening.
    """
    from shapely.geometry import Point

    from .rules.reinforcement_incomplete import ANCHOR_ON_LEG_SLACK_MM, MASK_TOLERANCE_MM

    if (item.get("net") or "") != run.net:
        return False
    kind = item["kind"]
    if kind == "via" or kind == "segment" or kind.startswith("pad"):
        # Same-net copper the run's own openings expose is the wire's
        # attachment, not a defect (#9419). An anchor flash or end hole is
        # tied to a confirmed anchor of this net, so whatever same-net track,
        # via or pad it uncovers -- on either mask side -- is copper the wire
        # is soldered to. Under the strip the same holds for a branch teeing
        # off the run, the adjoining wire's anchor, a layer-change via and a
        # wider or doubled segment. Different-net copper never reaches here.
        if opening_kind not in ("gr_line", "merged_region"):
            return True
        if (
            strip_union is not None
            and copper.intersection(strip_union.buffer(MASK_TOLERANCE_MM + uncertainty)).area
            > _AREA_EPSILON_MM2
        ):
            return True
    anchor_points = [Point(a) for a in run.anchors]
    if kind == "via":
        return any(
            copper.centroid.distance(point) <= MASK_TOLERANCE_MM + uncertainty
            for point in anchor_points
        )
    if kind == "segment":
        if (
            opening is not None
            and not opening.is_empty
            and opening.difference(copper.buffer(uncertainty)).area <= _AREA_EPSILON_MM2
        ):
            return True
        if strip_union is not None and (
            copper.difference(strip_union.buffer(MASK_TOLERANCE_MM + uncertainty)).area
            <= _AREA_EPSILON_MM2
        ):
            return True
    elif kind.startswith("pad"):
        if strip_union is not None and copper.intersection(strip_union).area > 0:
            return True
    else:
        return False
    # The track reaching an anchor, or a through-hole pad standing at one:
    # both are the run's own copper at its anchor even past the strip's end.
    return any(
        copper.buffer(ANCHOR_ON_LEG_SLACK_MM + uncertainty).contains(point)
        for point in anchor_points
    )


#: Conductors a verified solder land excuses on its own opening (issue
#: #11294): same-net routing whose copper the opening exposes inside the
#: declared contact. A pad is not routing and keeps its verdict there.
_SOLDER_LAND_CONDUCTOR_KINDS = ("segment", "arc", "via", "zone")

#: The sidecar rounds every coordinate to four decimals, so a contact
#: boundary declared point for point on a plotted edge can sit half a unit
#: (0.05 um) inside it at each vertex. mm; a quantization allowance like
#: ``_BOUNDARY_BAND_MM``, never a process clearance.
_LAND_COORDINATE_TOLERANCE_MM = 1e-4

#: Paste layers, by the mask side of the face they print on.
_PASTE_LAYER_FOR_MASK_SIDE = {"F.Mask": "F.Paste", "B.Mask": "B.Paste"}


@dataclass(frozen=True)
class SolderLandDeclaration:
    """One ``lands`` entry of a wire record, as written (issue #11294).

    ``entry`` is the JSON value under its own key; a reader that is not a
    JSON object is carried as written so the audit can name it. ``net``,
    ``layer`` and ``run`` come from the wire record the entry sits on.
    """

    run: str
    net: Any
    layer: Any
    record: dict[str, Any]
    index: int
    entry: Any

    @property
    def name(self) -> str:
        """``<ref>/<pad>`` as declared, for findings that name the land."""
        ref = self.entry.get("ref") if isinstance(self.entry, dict) else None
        pad = self.entry.get("pad") if isinstance(self.entry, dict) else None
        return f"{ref}/{pad}" if ref is not None and pad is not None else f"lands[{self.index}]"


def _land_point_list(value, minimum: int):
    """A declared point list as ``(x, y)`` tuples, or ``None`` when malformed.

    Each point is an object with finite numeric ``x`` and ``y`` (a JSON
    boolean is not a number here), in the sidecar's sheet-absolute frame.
    """
    if not isinstance(value, list) or len(value) < minimum:
        return None
    points = []
    for point in value:
        if not isinstance(point, dict):
            return None
        x = _finite_number(point.get("x"))
        y = _finite_number(point.get("y"))
        if x is None or y is None:
            return None
        points.append((x, y))
    return tuple(points)


def _finite_number(value) -> float | None:
    """A finite number that is not a JSON boolean, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _positive_number(value) -> float | None:
    """A finite positive number that is not a JSON boolean, else ``None``."""
    number = _finite_number(value)
    return number if number is not None and number > 0 else None


def solder_land_declarations(wires: Any) -> list[SolderLandDeclaration]:
    """Every ``lands`` entry of the board's wire records, in file order (#11294).

    A wire record may carry ``lands``, a list of hand-soldered contact
    declarations at its ends; a record without one declares nothing. Nothing
    is validated here: each entry is returned as written, so the assessment
    can audit a malformed one with its reason instead of dropping it.
    """
    declarations: list[SolderLandDeclaration] = []
    for record in wires or ():
        if not isinstance(record, dict) or not isinstance(record.get("lands"), list):
            continue
        for index, entry in enumerate(record["lands"]):
            declarations.append(
                SolderLandDeclaration(
                    run=_reinforce_run_label(record),
                    net=record.get("net"),
                    layer=record.get("layer"),
                    record=record,
                    index=index,
                    entry=entry,
                )
            )
    return declarations


@dataclass
class SolderLand:
    """One declared hand-soldered wire land resolved against the native design.

    ``reason`` is ``None`` for a verified contact (``_solder_lands`` lists
    every condition); otherwise it names the first one that failed, and
    ``physical_defect`` says whether that is a board defect (an opening,
    backing, foreign-copper, web or paste fault: an error) or a declaration
    the board does not bear out (a stale or ambiguous pad, a mismatched net
    or face, a tail that misses the land, a malformed entry or an unavailable
    measurement: a warning, since nothing was cleared on its word). The
    evidence fields hold what was measured before the failure, ``None`` for
    what was never reached.
    """

    declaration: SolderLandDeclaration
    label: str | None = None
    pad_uuid: str | None = None
    location_mm: tuple[float, float] | None = None
    reason: str | None = None
    physical_defect: bool = False
    foreign_copper_band: str | None = None
    opening_area_mm2: float | None = None
    unsupported_area_mm2: float | None = None
    foreign_copper_clearance_mm: float | None = None
    mask_web_mm: float | None = None
    paste_free: bool | None = None
    tail_on_land: bool | None = None

    def audit(self) -> dict[str, Any]:
        """The ``intent_audit`` entry for this land, accepted or rejected."""
        declaration = self.declaration
        entry = {
            "kind": "solder_land",
            "declaration": {
                "run": declaration.run,
                "net": declaration.net,
                "layer": declaration.layer,
                "lands_index": declaration.index,
                "land": declaration.entry,
            },
            "accepted": self.reason is None,
            "reason": self.reason or "declared contact verified against the native design",
            "land": self.label or declaration.name,
            "pad_uuid": self.pad_uuid,
            "location_mm": self.location_mm,
            "physical_defect": self.physical_defect,
            "foreign_copper_band": self.foreign_copper_band,
            "opening_area_mm2": self.opening_area_mm2,
            "unsupported_area_mm2": self.unsupported_area_mm2,
            "foreign_copper_clearance_mm": self.foreign_copper_clearance_mm,
            "mask_web_mm": self.mask_web_mm,
            "paste_free": self.paste_free,
            "tail_on_land": self.tail_on_land,
        }
        return entry


def _solder_lands(geometry, policy, uncertainty, wires: Any) -> list[SolderLand]:
    """Resolve every declared solder land against the native inventory (#11294).

    A declaration is verified only when the board proves all of it, and the
    first failure is the reason recorded on the returned land:

    1. The wire record names a net and an outer copper layer, and the entry
       names a footprint reference and pad number.
    2. Exactly one native pad answers to that reference and number: none is a
       stale declaration, several an ambiguous one (repeated pad numbers).
    3. That pad carries the record's net, and its copper and mask on the
       record's face (a declared ``side`` must agree with that face).
    4. Positive paste evidence says the pad is authored on no paste layer of
       that face; a worker that reported none proves nothing.
    5. The declared contact is a valid polygon, and the pad's plotted mask
       opening lies inside it.
    6. The opening exposes no different-net copper, and same-net copper on the
       layer backs all of it: the unsupported area is zero.
    7. The declared physical tail terminates on the opening (an endpoint in
       it) -- a track continuing beyond the land is not the tail.
    8. The tail's swept envelope clears every conductor on the layer not on
       the record's net by the policy clearance, outside the construction
       budget.
    9. The opening is not bridged: another opening on the face stands off by
       more than the budget (the mask web).

    An incomplete assessment verifies nothing. Nothing here edits the board
    or the sidecar.
    """
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union

    from kicad_tools.pcb.reinforce import MASK_LAYER_FOR_COPPER
    from kicad_tools.physics.wire_gauge import bare_copper_diameter_mm

    objects = geometry.objects
    lands: list[SolderLand] = []
    for declaration in solder_land_declarations(wires):
        land = SolderLand(declaration=declaration)
        lands.append(land)

        def fail(reason: str, physical: bool = False):
            land.reason = reason
            land.physical_defect = physical

        entry = declaration.entry
        run = f" (reinforce run {declaration.run})"
        net, layer = declaration.net, declaration.layer
        if not isinstance(net, str) or not net or layer not in MASK_LAYER_FOR_COPPER:
            fail(f"wire record names no net or outer copper layer{run}")
            continue
        if not isinstance(entry, dict):
            fail(f"land entry is not a JSON object{run}")
            continue
        ref, pad = entry.get("ref"), entry.get("pad")
        if isinstance(ref, bool) or isinstance(pad, bool) or ref is None or pad is None:
            fail(f"land names no footprint reference or pad number{run}")
            continue
        if geometry.errors:
            fail(f"mask assessment coverage is incomplete, so the land was not measured{run}")
            continue
        mask_side = MASK_LAYER_FOR_COPPER[layer]
        label = f"{ref}/{pad}"
        matches = [
            (identity, item)
            for identity, item in objects.items()
            if item["kind"].startswith("pad:")
            and item.get("footprint_ref") == str(ref)
            and item.get("pad_number") == str(pad)
        ]
        if not matches:
            fail(f"no native pad {label} on the board (stale declaration){run}")
            continue
        if len(matches) > 1:
            fail(f"pad {label} is ambiguous: {len(matches)} native pads answer to it{run}")
            continue
        identity, item = matches[0]
        land.pad_uuid = identity
        land.label = f"pad:{label}"
        side = entry.get("side")
        if side is not None and side not in (mask_side[0], mask_side):
            fail(f"land declares side {side!r}, not the record's {mask_side[0]!r}{run}")
            continue
        if item["net"] != net:
            fail(f"{land.label} is on net {item['net'] or '(none)'}, the wire record on {net}{run}")
            continue
        shape = item["layers_geometry"].get(mask_side)
        copper = item["layers_geometry"].get(layer)
        native = geometry.exported.layers.get(mask_side)
        if shape is None or shape.is_empty or native is None:
            fail(f"{land.label} plots no mask material on {mask_side}{run}")
            continue
        if copper is None or copper.is_empty:
            fail(f"{land.label} has no copper on {layer}{run}")
            continue
        opening = native.intersection(shape.buffer(uncertainty))
        if opening.is_empty:
            fail(f"{land.label} plots no mask material on {mask_side}{run}")
            continue
        land.location_mm = (opening.centroid.x, opening.centroid.y)
        paste_layers = item.get("paste_layers")
        if not isinstance(paste_layers, list):
            fail(f"paste evidence unavailable for {land.label}{run}")
            continue
        paste_layer = _PASTE_LAYER_FOR_MASK_SIDE[mask_side]
        land.paste_free = paste_layer not in paste_layers
        if not land.paste_free:
            fail(f"paste layer {paste_layer} is authored on the contact {land.label}", True)
            continue
        points = _land_point_list(entry.get("contact"), 3)
        contact = Polygon(points) if points else Polygon()
        if contact.is_empty or not contact.is_valid or contact.area <= _AREA_EPSILON_MM2:
            fail(f"declared contact of {label} is not a valid polygon{run}")
            continue
        land.opening_area_mm2 = opening.area
        excess = opening.difference(contact.buffer(_LAND_COORDINATE_TOLERANCE_MM + uncertainty))
        if excess.area > _AREA_EPSILON_MM2:
            fail(
                f"plotted mask opening of {land.label} exceeds its declared contact by "
                f"{excess.area:.6g} mm²",
                True,
            )
            continue
        same_net: list[Any] = []
        foreign: list[Any] = []
        for other in objects.values():
            other_copper = other["layers_geometry"].get(layer)
            if other_copper is None or other_copper.is_empty:
                continue
            (same_net if other["net"] == net else foreign).append(other_copper)
        backing = unary_union(same_net) if same_net else Polygon()
        foreign_copper = unary_union(foreign) if foreign else Polygon()
        exposed_foreign = opening.intersection(foreign_copper).area
        land.unsupported_area_mm2 = opening.difference(backing).area
        if exposed_foreign > _AREA_EPSILON_MM2:
            fail(
                f"mask opening of {land.label} exposes copper not on net {net} "
                f"({exposed_foreign:.6g} mm²)",
                True,
            )
            continue
        if opening.difference(backing.buffer(uncertainty)).area > _AREA_EPSILON_MM2:
            fail(
                f"mask opening of {land.label} extends beyond its same-net copper backing by "
                f"{land.unsupported_area_mm2:.6g} mm²",
                True,
            )
            continue
        tail = entry.get("tail")
        if not isinstance(tail, dict):
            fail(f"declared tail of {label} is not a polyline of at least two points{run}")
            continue
        tail_points = _land_point_list(tail.get("points"), 2)
        if tail_points is None:
            fail(f"declared tail of {label} is not a polyline of at least two points{run}")
            continue
        width = _positive_number(tail.get("width_mm"))
        if width is None:
            width = _positive_number(declaration.record.get("bare_diameter_mm"))
        if width is None and _record_awg(declaration.record) is not None:
            width = bare_copper_diameter_mm(_record_awg(declaration.record))
        if width is None:
            fail(
                f"tail width unavailable for {label} (no width_mm, bare_diameter_mm or gauge){run}"
            )
            continue
        land.tail_on_land = any(
            opening.buffer(_LAND_COORDINATE_TOLERANCE_MM).intersects(Point(p))
            for p in (tail_points[0], tail_points[-1])
        )
        if not land.tail_on_land:
            fail(f"declared tail of {label} does not terminate on the land{run}")
            continue
        envelope = LineString(tail_points).buffer(width / 2)
        if not foreign_copper.is_empty:
            clearance = envelope.distance(foreign_copper)
            land.foreign_copper_clearance_mm = clearance
            band = _clearance_band(clearance, policy, uncertainty)
            land.foreign_copper_band = band
            if band in ("violation", "uncertain"):
                if band == "violation":
                    relation = f"under the {policy.clearance_mm:.6g} mm clearance"
                else:
                    relation = (
                        f"within the construction budget of the {policy.clearance_mm:.6g} mm "
                        "clearance, which the measurement cannot separate from a violation"
                    )
                fail(
                    f"wire envelope of {label} is {clearance:.6g} mm from copper not on net "
                    f"{net}, {relation}",
                    True,
                )
                continue
        others = native.difference(shape)
        if not others.is_empty:
            web = opening.distance(others)
            land.mask_web_mm = web
            if web <= uncertainty:
                fail(f"mask opening of {land.label} is bridged to another opening{run}", True)
    return lands


#: The widest stand-off, mm, at which another mask opening is still measured
#: as the web beside a declared surface strip (issue #11472). Beyond it the
#: web is reported as unmeasured, never as a limit.
_STRIP_WEB_REACH_MM = 1.0


@dataclass(frozen=True)
class SurfaceStripDeclaration:
    """One ``surface_strips`` entry of the sidecar, as written (issue #11472).

    ``entry`` is the JSON value under its own key; one that is not a JSON
    object is carried as written so the audit can name it.
    """

    index: int
    entry: Any

    @property
    def name(self) -> str:
        """The declared graphic UUID, for findings that name the strip."""
        uuid = self.entry.get("graphic_uuid") if isinstance(self.entry, dict) else None
        return (
            f"strip:{uuid[:8]}"
            if isinstance(uuid, str) and uuid
            else f"surface_strips[{self.index}]"
        )


def surface_strip_declarations(strips: Any) -> list[SurfaceStripDeclaration]:
    """Every ``surface_strips`` entry of the board's sidecar, in file order (#11472).

    Nothing is validated here: each entry is returned as written, so the
    assessment can audit a malformed one with its reason instead of dropping
    it.
    """
    return [SurfaceStripDeclaration(i, entry) for i, entry in enumerate(strips or ())]


@dataclass
class SurfaceStrip:
    """One declared surface-soldered mask strip resolved against the native design.

    ``reason`` is ``None`` for a verified strip (``_surface_strips`` lists every
    condition); otherwise it names the first one that failed, and
    ``physical_defect`` says whether that is a board defect (a misplaced,
    unbacked, bridged or foreign-exposing opening, or disconnected backing
    copper: an error) or a declaration the board does not bear out (a
    malformed, stale, ambiguous or conflicting entry, a mismatched net or
    incomplete coverage: a warning, since nothing was cleared on its word).
    The evidence fields hold what was measured before the failure, ``None``
    for what was never reached.
    """

    declaration: SurfaceStripDeclaration
    label: str | None = None
    graphic_uuid: str | None = None
    mask_side: str | None = None
    pad_labels: tuple[str, ...] = ()
    pad_uuids: tuple[str, ...] = ()
    net: str | None = None
    location_mm: tuple[float, float] | None = None
    reason: str | None = None
    physical_defect: bool = False
    opening_area_mm2: float | None = None
    unsupported_area_mm2: float | None = None
    foreign_exposed_mm2: float | None = None
    mask_web_mm: float | None = None

    def fail(self, reason: str, physical: bool = False) -> None:
        self.reason = reason
        self.physical_defect = physical

    def audit(self) -> dict[str, Any]:
        """The ``intent_audit`` entry for this strip, accepted or rejected."""
        declaration = self.declaration
        return {
            "kind": "surface_strip",
            "declaration": {"surface_strips_index": declaration.index, "strip": declaration.entry},
            "accepted": self.reason is None,
            "reason": self.reason or "declared strip verified against the native design",
            "strip": self.label or declaration.name,
            "graphic_uuid": self.graphic_uuid,
            "layer": self.mask_side,
            "pads": list(self.pad_labels),
            "pad_uuids": list(self.pad_uuids),
            "net": self.net,
            "location_mm": self.location_mm,
            "physical_defect": self.physical_defect,
            "opening_area_mm2": self.opening_area_mm2,
            "unsupported_area_mm2": self.unsupported_area_mm2,
            "foreign_exposed_mm2": self.foreign_exposed_mm2,
            "mask_web_mm": self.mask_web_mm,
        }


def _surface_strips(geometry, uncertainty, strips: Any) -> list[SurfaceStrip]:
    """Resolve every declared surface strip against the native inventory (#11472).

    A declaration is verified only when the board proves all of it, and the
    first failure is the reason recorded on the returned strip:

    1. The entry is a JSON object with a ``layer`` of ``F.Mask``/``B.Mask``, a
       ``graphic_uuid`` and exactly two distinct ``{ref, pad}`` pairs, and no
       other entry declares the same graphic.
    2. The mask assessment's coverage is complete.
    3. The graphic is a board-level, non-text mask graphic (``gr_*`` with no
       parent footprint) that plots mask material on the layer.
    4. Each pad resolves to exactly one native pad; both carry the same
       identified net, and copper and mask on the layer's face.
    5. The plotted opening joins both pads' openings and copper.
    6. The opening exposes no copper of another net.
    7. The opening stands off every other mask opening by more than the
       construction budget (no third opening is bridged).
    8. Same-net copper under the opening is one continuous connection between
       the two pads.
    9. Same-net copper backs all of the opening: the unsupported area is zero.

    (The reinforce-run attribution of the graphic is checked by the caller,
    which alone knows the runs' openings.) Nothing here edits the board or
    the sidecar, and nothing is credited as a wire anchor or as ampacity.
    """
    from shapely.ops import unary_union

    objects = geometry.objects
    declared: dict[str, int] = {}
    for declaration in surface_strip_declarations(strips):
        uuid = (
            declaration.entry.get("graphic_uuid") if isinstance(declaration.entry, dict) else None
        )
        if isinstance(uuid, str) and uuid:
            declared[uuid] = declared.get(uuid, 0) + 1

    resolved: list[SurfaceStrip] = []
    for declaration in surface_strip_declarations(strips):
        strip = SurfaceStrip(declaration=declaration)
        resolved.append(strip)
        entry = declaration.entry
        if not isinstance(entry, dict):
            strip.fail("surface_strips entry is not a JSON object")
            continue
        mask_side, uuid, pads = entry.get("layer"), entry.get("graphic_uuid"), entry.get("pads")
        if mask_side not in ("F.Mask", "B.Mask"):
            strip.fail(f"strip layer {mask_side!r} is not F.Mask or B.Mask")
            continue
        if not isinstance(uuid, str) or not uuid:
            strip.fail("strip names no graphic_uuid")
            continue
        strip.mask_side = mask_side
        strip.graphic_uuid = uuid
        strip.label = f"strip:{uuid[:8]}"
        names: list[tuple[str, str]] = []
        for pad in pads if isinstance(pads, list) else ():
            ref = pad.get("ref") if isinstance(pad, dict) else None
            number = pad.get("pad") if isinstance(pad, dict) else None
            if (
                not isinstance(ref, str)
                or not ref
                or isinstance(number, bool)
                or not isinstance(number, (str, int))
                or str(number) == ""
            ):
                names = []
                break
            names.append((ref, str(number)))
        if len(names) != 2 or len(set(names)) != 2:
            strip.fail("strip must name exactly two distinct pads as {ref, pad}")
            continue
        strip.pad_labels = tuple(f"pad:{ref}/{number}" for ref, number in names)
        if declared[uuid] > 1:
            strip.fail(
                f"graphic {uuid} is declared by {declared[uuid]} surface_strips entries "
                "(conflicting declarations)"
            )
            continue
        if geometry.errors:
            strip.fail("mask assessment coverage is incomplete, so the strip was not measured")
            continue
        graphic = objects.get(uuid)
        if graphic is None:
            strip.fail(f"no native graphic {uuid} on the board (stale declaration)")
            continue
        if (
            not graphic["kind"].startswith("gr_")
            or graphic["kind"] in ("gr_text", "gr_text_box")
            or graphic.get("parent_uuid")
        ):
            strip.fail(f"{uuid} is a {graphic['kind']}, not a board-level mask graphic")
            continue
        shape = graphic["layers_geometry"].get(mask_side)
        native = geometry.exported.layers.get(mask_side)
        if shape is None or shape.is_empty or native is None:
            strip.fail(f"graphic {uuid} plots no mask material on {mask_side}")
            continue
        opening = native.intersection(shape.buffer(uncertainty))
        if opening.is_empty:
            strip.fail(f"graphic {uuid} plots no mask material on {mask_side}")
            continue
        strip.location_mm = (opening.centroid.x, opening.centroid.y)
        strip.opening_area_mm2 = opening.area
        copper_layer = mask_side.replace(".Mask", ".Cu")
        pad_items: list[tuple[str, dict[str, Any]]] = []
        for (ref, number), label in zip(names, strip.pad_labels, strict=True):
            matches = [
                (identity, item)
                for identity, item in objects.items()
                if item["kind"].startswith("pad:")
                and item.get("footprint_ref") == ref
                and item.get("pad_number") == number
            ]
            if not matches:
                strip.fail(f"no native pad {label} on the board (stale declaration)")
                break
            if len(matches) > 1:
                strip.fail(f"pad {label} is ambiguous: {len(matches)} native pads answer to it")
                break
            pad_items.append(matches[0])
        if len(pad_items) != 2:
            continue
        strip.pad_uuids = tuple(identity for identity, _ in pad_items)
        nets = {item["net"] for _, item in pad_items}
        if len(nets) != 1 or not next(iter(nets)):
            carried = (
                " and ".join(item["net"] or "(no net)" for _, item in pad_items)
                if len(nets) != 1
                else "no named net"
            )
            strip.fail(f"pads are on {carried}: a strip joins two lands of one identified net")
            continue
        net = strip.net = next(iter(nets))
        pad_masks, pad_coppers = [], []
        for (_, item), label in zip(pad_items, strip.pad_labels, strict=True):
            pad_mask = item["layers_geometry"].get(mask_side)
            pad_copper = item["layers_geometry"].get(copper_layer)
            if pad_mask is None or pad_mask.is_empty:
                strip.fail(f"{label} plots no mask material on {mask_side}")
                break
            if pad_copper is None or pad_copper.is_empty:
                strip.fail(f"{label} has no copper on {copper_layer}")
                break
            pad_masks.append(pad_mask)
            pad_coppers.append(pad_copper)
        if len(pad_masks) != 2:
            continue
        pad_openings = [native.intersection(m.buffer(uncertainty)) for m in pad_masks]
        joined = [
            not pad_open.is_empty
            and opening.buffer(uncertainty).intersects(pad_open)
            and opening.intersection(pad_copper).area > _AREA_EPSILON_MM2
            for pad_open, pad_copper in zip(pad_openings, pad_coppers, strict=True)
        ]
        if not all(joined):
            missed = next(name for name, ok in zip(strip.pad_labels, joined, strict=True) if not ok)
            strip.fail(f"plotted strip opening does not join {missed}'s opening and copper", True)
            continue
        same_net: list[Any] = []
        foreign: list[Any] = []
        for other_item in objects.values():
            other_copper = other_item["layers_geometry"].get(copper_layer)
            if other_copper is None or other_copper.is_empty:
                continue
            (same_net if other_item["net"] == net else foreign).append(other_copper)
        backing = unary_union(same_net)
        foreign_copper = unary_union(foreign) if foreign else None
        strip.foreign_exposed_mm2 = (
            opening.intersection(foreign_copper).area if foreign_copper is not None else 0.0
        )
        if strip.foreign_exposed_mm2 > _AREA_EPSILON_MM2:
            strip.fail(
                f"strip opening exposes copper not on net {net} "
                f"({strip.foreign_exposed_mm2:.6g} mm²)",
                True,
            )
            continue
        group = unary_union([opening, *pad_openings])
        reach = group.buffer(_STRIP_WEB_REACH_MM)
        web = None
        for identity, item in objects.items():
            if identity == uuid or identity in strip.pad_uuids:
                continue
            other = item["layers_geometry"].get(mask_side)
            if other is None or other.is_empty or not other.intersects(reach):
                continue
            distance = other.distance(group)
            web = distance if web is None else min(web, distance)
        strip.mask_web_mm = web
        if web is not None and web <= uncertainty:
            strip.fail("plotted strip opening is bridged to a third mask opening", True)
            continue
        strip.unsupported_area_mm2 = opening.difference(backing).area
        under = backing.buffer(uncertainty).intersection(opening.buffer(uncertainty))
        pieces = list(under.geoms) if hasattr(under, "geoms") else [under]
        if not any(
            not piece.is_empty
            and piece.intersects(pad_coppers[0])
            and piece.intersects(pad_coppers[1])
            for piece in pieces
        ):
            strip.fail(
                f"same-net copper under the strip does not connect {strip.pad_labels[0]} "
                f"to {strip.pad_labels[1]} continuously",
                True,
            )
            continue
        if opening.difference(backing.buffer(uncertainty)).area > _AREA_EPSILON_MM2:
            strip.fail(
                f"strip opening extends beyond its same-net copper backing by "
                f"{strip.unsupported_area_mm2:.6g} mm²",
                True,
            )
    return resolved


def _clearance_band(distance, policy, uncertainty) -> str:
    """``violation`` / ``uncertain`` / ``warning`` / ``ok`` for a measured clearance.

    The same three-way split the measurements use: under the clearance
    outside the budget is a violation, within the budget of it uncertain,
    between the clearance and the warning clearance a warning, beyond that
    clean.
    """
    if distance < policy.clearance_mm - uncertainty:
        return "violation"
    if distance <= policy.clearance_mm + uncertainty:
        return "uncertain"
    if (
        policy.warning_clearance_mm is not None
        and distance <= policy.warning_clearance_mm + uncertainty
    ):
        return "warning"
    return "ok"


#: pcbnew ZONE_CONNECTION codes (black-box read on the pinned image, #9284).
_ZONE_CONNECTION_INHERITED = -1
_ZONE_CONNECTION_THERMAL = 1
_ZONE_CONNECTION_SOLID = 2
_ZONE_CONNECTION_THT_THERMAL = 3

#: pcbnew draws at most four thermal spokes per pad.
_MAX_THERMAL_SPOKES = 4


def _effective_connection(owner, zone):
    """``(code, pad, pour)`` for the pad's effective zone connection to *zone*, or None.

    Precedence as pcbnew stores it: the pad's own zone-connection override,
    else its footprint's, else the zone's. None when either side carries no
    connection data (older worker output): callers fail closed.
    """
    pad = owner.get("zone_connection")
    pour = zone.get("zone_connection")
    if not isinstance(pad, dict) or not isinstance(pour, dict):
        return None
    if "pad" not in pad or "pad_connection" not in pour:
        return None
    effective = pad["pad"]
    if effective == _ZONE_CONNECTION_INHERITED:
        effective = pad["footprint"]
    if effective == _ZONE_CONNECTION_INHERITED:
        effective = pour["pad_connection"]
    return effective, pad, pour


def _declared_thermal(owner, zone):
    """``(relief_gap_mm, spoke_width_mm)`` when the pad declares thermal relief to *zone*.

    Thermal relief only (or "thermal for through-hole pads" on a plated
    through-hole pad); a solid, none, or unknown connection returns None. Gap
    and spoke width are the pad's overrides when set, else the zone's. Custom
    ``zone_connection`` DRC rules never get here: they make the native run
    incomplete.
    """
    resolved = _effective_connection(owner, zone)
    if resolved is None:
        return None
    effective, pad, pour = resolved
    thermal = effective == _ZONE_CONNECTION_THERMAL or (
        effective == _ZONE_CONNECTION_THT_THERMAL and pad["plated_through"]
    )
    if not thermal:
        return None
    gap = pad["thermal_gap_mm"] if pad["thermal_gap_mm"] is not None else pour["thermal_gap_mm"]
    spoke = (
        pad["thermal_spoke_width_mm"]
        if pad["thermal_spoke_width_mm"] is not None
        else pour["thermal_spoke_width_mm"]
    )
    if not gap or not spoke or gap <= 0 or spoke <= 0:
        return None
    return gap, spoke


def _declared_solid(owner, zone):
    """True when the pad's effective connection to *zone* is solid.

    pcbnew's solid code, or "thermal for through-hole pads" on a pad that is
    not plated through-hole (an SMD pad), which pcbnew joins solid.
    """
    resolved = _effective_connection(owner, zone)
    if resolved is None:
        return False
    effective, pad, _pour = resolved
    return effective == _ZONE_CONNECTION_SOLID or (
        effective == _ZONE_CONNECTION_THT_THERMAL and not pad["plated_through"]
    )


def _own_pour_thermal(opening, copper, owner_copper, owner, item, margin, band, uncertainty):
    """``(qualifies, spokes, excess_mm2, gap_mm, spoke_mm)`` for issue #9284.

    The fab evidence (#8858, JLCDFM on board 01) covers a pad joined to its
    own same-net pour by **thermal spokes** at 0 mm mask expansion, with the
    pour body a relief gap (0.2 and 0.3 mm there) away. It excuses exactly
    that, and every condition is required:

    1. The owner is a plain pad shape with a non-negative mask margin.
    2. The pad declares thermal relief to this zone (``_declared_thermal``,
       pcbnew's own connection data).
    3. Direct connection: the fill overlaps the pad beyond ``u``.
    4. Nothing exposed beyond the pad: ``opening ∩ fill − pad.buffer(u)`` is
       empty, so a positive expansion with spoke copper in its ring fails.
    5. Within ``band`` of the opening (the rule's whole examined reach: the
       warning clearance, or the danger clearance without one) the fill is
       spokes and nothing else. Each connected piece of
       ``(fill − opening.buffer(u)) ∩ opening.buffer(band + u)`` must touch
       the pad, run out to the band's outer edge, meet each of the band's two
       edges along no more than ``1.45 × spoke_width`` (so pour body lying
       along the band's outer edge never rides in on a spoke), not wrap
       around the pad, and hold at most ``1.45 × spoke_width × band`` (one
       perpendicular crossing, 1.45 as for track entries); there are 1 to 4
       of them. Any
       other copper in the band -- the pour body nearer than ``band``, an
       island, a wider spoke -- is the returned excess and fails the class.

    So the excused copper is the spokes, each crossing the pad edge, and
    nothing else; the pour body must lie beyond ``band`` of the opening.
    """
    declared = _declared_thermal(owner, item)
    if (
        owner["kind"] not in _WITHIN_OWN_PAD_OWNER_KINDS
        or margin < 0
        or declared is None
        or owner_copper.buffer(-uncertainty).intersection(copper.buffer(-uncertainty)).area <= 0
        or opening.intersection(copper).difference(owner_copper.buffer(uncertainty)).area
        > _AREA_EPSILON_MM2
    ):
        return False, None, None, None, None
    gap, spoke = declared
    inner = opening.buffer(uncertainty)
    outer = opening.buffer(band + uncertainty)
    ring = copper.difference(inner).intersection(outer)
    pieces = [
        piece
        for piece in (getattr(ring, "geoms", None) or [ring])
        if piece.geom_type in ("Polygon", "MultiPolygon") and piece.area > _AREA_EPSILON_MM2
    ]
    pieces = [p for piece in pieces for p in (getattr(piece, "geoms", None) or [piece])]
    tolerance = max(uncertainty, 1e-6)
    cap = _ENTRY_CROSSING_FACTOR * spoke * band
    # A spoke meets each edge of the band across its own width only. Pour
    # body inside the band lies *along* the outer edge, so a piece whose
    # contact with either edge is longer than one crossing is not a spoke,
    # however little area the body adds to it.
    contact_cap = _ENTRY_CROSSING_FACTOR * spoke + 4 * tolerance
    inner_edge = inner.boundary.buffer(tolerance)
    outer_edge = outer.boundary.buffer(tolerance)
    centre = opening.representative_point()
    spokes = 0
    excess = 0.0
    for piece in pieces:
        if (
            piece.area <= cap + _AREA_EPSILON_MM2
            and piece.distance(inner) <= tolerance
            and piece.distance(outer.boundary) <= tolerance
            and piece.boundary.intersection(inner_edge).length <= contact_cap
            and piece.boundary.intersection(outer_edge).length <= contact_cap
            and not piece.convex_hull.contains(centre)
        ):
            spokes += 1
        else:
            excess += piece.area
    if spokes > _MAX_THERMAL_SPOKES:
        excess = sum(piece.area for piece in pieces)
    qualifies = spokes >= 1 and excess <= _AREA_EPSILON_MM2
    return qualifies, spokes, excess, gap, spoke


def _spoke_shoulders(contact, centre, copper, walls, reach, tolerance):
    """Does this pad-rim contact run between parallel walls into a wider pour?

    Return None for a broad contact, False for a straight strip and True when
    the strip opens into more copper on both sides before its centreline ends.
    """
    from shapely.geometry import LineString, Point

    if contact.is_ring or contact.convex_hull.distance(centre) <= tolerance:
        return None
    ends = [Point(contact.coords[0]), Point(contact.coords[-1])]
    middle = Point((ends[0].x + ends[1].x) / 2, (ends[0].y + ends[1].y) / 2)
    # Read the tangent of the copper boundary on either side of each rim
    # crossing. A spoke can cross a flat or curved pad at any angle.
    outward = (middle.x - centre.x, middle.y - centre.y)
    directions = []
    sample = 4 * tolerance
    for end in ends:
        wall = min(walls, key=end.distance)
        where = wall.project(end)
        before = wall.interpolate((where - sample) % wall.length)
        after = wall.interpolate((where + sample) % wall.length)
        dx, dy = after.x - before.x, after.y - before.y
        length = math.hypot(dx, dy)
        if length < 2 * sample - tolerance:
            return None
        if dx * outward[0] + dy * outward[1] < 0:
            length = -length
        directions.append((dx / length, dy / length))
    (dx, dy), (other_x, other_y) = directions
    if math.hypot(dx - other_x, dy - other_y) * sample > 2 * tolerance:
        return None

    def outward_ray(point):
        return LineString([(point.x, point.y), (point.x + dx * reach, point.y + dy * reach)])

    # A zone edge clipping the pad can leave a strip too. On a relief spoke,
    # a ray just outside each wall crosses the gap then meets the pour body.
    # The strip's centreline must stay in copper up to those shoulders.
    width = (ends[0].x - ends[1].x) * -dy + (ends[0].y - ends[1].y) * dx
    if abs(width) <= 4 * tolerance:
        return None
    outside = outward_ray(middle).difference(copper)
    limit = middle.distance(outside) if not outside.is_empty else reach
    offset = math.copysign(4 * tolerance, width)
    for end, side in zip(ends, (offset, -offset), strict=True):
        flank = Point(end.x - dy * side, end.y + dx * side)
        body = outward_ray(flank).intersection(copper)
        along = (end.x - middle.x) * dx + (end.y - middle.y) * dy
        if (
            body.is_empty
            or not 2 * tolerance < flank.distance(body) < limit - along + 2 * tolerance
        ):
            return False
    return True


def _own_pour_solid(opening, copper, owner_copper, owner, item, margin, band, uncertainty):
    """True when *item* is the pour a plain pad is solid-connected to (issue #9436).

    Fab evidence (JLCDFM on the consumer board of #9436: 13 such pads, 0 mm
    expansion, 0 danger / 0 warning) covers exactly this, and every condition
    is required:

    1. The owner is a plain pad shape with a non-negative mask margin.
    2. The pad's effective zone connection is solid (``_declared_solid``).
    3. Direct connection: the fill overlaps the pad beyond ``u``.
    4. Nothing exposed beyond the pad: ``opening ∩ fill − pad.buffer(u)`` is
       empty, so a positive expansion with pour in its ring fails.
    5. No same-zone island: every connected piece of the fill within ``band``
       of the opening touches the pad. A zone is one conductor, so an island
       of it beside the opening would otherwise ride in on the joined pour.
    6. The actual join is solid. A spoke-only join has parallel-sided copper
       crossings at the pad rim and widens into the pour beyond the relief
       gap. A solid zone may clip the pad or have neighbouring clearance
       cutouts. Their voids alone are not evidence of a relief.
    """
    if (
        owner["kind"] not in _WITHIN_OWN_PAD_OWNER_KINDS
        or margin < 0
        or not _declared_solid(owner, item)
        or owner_copper.buffer(-uncertainty).intersection(copper.buffer(-uncertainty)).area <= 0
        or opening.intersection(copper).difference(owner_copper.buffer(uncertainty)).area
        > _AREA_EPSILON_MM2
    ):
        return False
    tolerance = max(uncertainty, 1e-6)
    pad_zone = owner_copper.buffer(tolerance)
    region = opening.buffer(band + uncertainty)
    near = copper.intersection(region)
    for piece in getattr(near, "geoms", None) or [near]:
        if (
            piece.geom_type in ("Polygon", "MultiPolygon")
            and piece.area > _AREA_EPSILON_MM2
            and not piece.buffer(tolerance).intersects(pad_zone)
        ):
            return False
    from shapely import line_merge  # type: ignore[import-untyped]

    rim = line_merge(owner_copper.boundary.intersection(copper))
    contacts = [
        edge
        for edge in getattr(rim, "geoms", [rim])
        if edge.geom_type == "LineString" and edge.length > 2 * tolerance
    ]
    if not contacts:
        return False
    if rim.is_ring:
        return True
    boundary = near.boundary
    walls = list(getattr(boundary, "geoms", [boundary]))
    xmin, ymin, xmax, ymax = copper.bounds
    reach = math.hypot(xmax - xmin, ymax - ymin) + owner_copper.length
    shoulders = [
        _spoke_shoulders(contact, owner_copper.centroid, copper, walls, reach, tolerance)
        for contact in contacts
    ]
    return None in shoulders or not any(shoulders)


def assess_attributed_geometry(geometry, policy, intents=(), reinforce_wires=(), surface_strips=()):
    """Measure actual native mask against independently retained source copper.

    Distances are millimetres; exposure is area in square millimetres, never
    mislabeled as penetration depth. Exact-limit measurements remain uncertain
    within the native/Gerber construction budget, and cannot certify a pass.

    ``reinforce_wires`` are the ``<board>.reinforcement.json`` records of the
    board's reinforce runs (issue #9315); their openings attribute to the run
    and the run's own copper measures as info (see the module docstring).
    ``surface_strips`` are the sidecar's declared surface-soldered mask strips
    (issue #11472); a verified one's opening exposes its own net's copper as
    info, and every declaration is audited.
    """
    # The shapely.geometry stubs error is consumed at the first import site
    # (_conductor_endpoints above); a second ignore here would read as unused.
    from shapely import STRtree
    from shapely.geometry import GeometryCollection, MultiPoint, box
    from shapely.ops import nearest_points, unary_union

    binding = source_binding(geometry)
    result = MaskCopperAssessment(
        coverage="complete" if not geometry.errors else "incomplete",
        reasons=list(geometry.errors),
        policy=policy,
        binding=binding,
        geometry_provenance={"export": geometry.exported.to_dict(), "objects": geometry.provenance},
    )
    result.geometry_provenance["source_objects"] = {
        identity: {
            "kind": item["kind"],
            "net": item["net"],
            "margin_mm": item["margin_mm"],
            "margin_source": item.get("margin_source", "native effective expansion"),
            "layers_wkt": {
                layer: geometry.exported.geometry_wkt(shape)
                for layer, shape in item["layers_geometry"].items()
            },
        }
        for identity, item in geometry.objects.items()
    }
    # The native plot construction error comes from the captured board's
    # m_MaxError (typically 5um for custom/chamfer polygons). Both the mask
    # contribution and the adjacent copper may be independently constructed,
    # so add both bounds, then 4nm for Gerber reconstruction/rounding.
    # This is uncertainty, never a process clearance allowance.
    uncertainty = construction_uncertainty_mm(
        geometry.provenance.get("max_error_mm_per_construction", 0)
    )
    approved = {}
    for intent in intents:
        owner = geometry.objects.get(intent.owner_uuid)
        conductor = geometry.objects.get(intent.conductor_uuid)
        layer = intent.mask_side.replace(".Mask", ".Cu")
        reason = None
        if intent.binding != binding:
            reason = "stale source/export binding"
        elif not owner or not conductor or intent.owner_uuid == intent.conductor_uuid:
            reason = "missing or invalid source identity"
        elif not owner["kind"].startswith("pad:") or conductor["kind"] not in (
            "segment",
            "arc",
            "via",
            "zone",
        ):
            reason = "intent is limited to a pad and a directly connected conductor"
        elif (
            intent.mask_side not in owner["layers_geometry"]
            or layer not in conductor["layers_geometry"]
        ):
            reason = "wrong side or conductor layer"
        elif not owner["net"] or owner["net"] != conductor["net"]:
            reason = "connection must share an identified net"
        else:
            a = owner["layers_geometry"].get(layer, GeometryCollection())
            b = conductor["layers_geometry"][layer]
            if a.buffer(-uncertainty).intersection(b.buffer(-uncertainty)).area <= 0:
                reason = "direct physical owner-to-conductor connection unproven"
        result.intent_audit.append(
            {
                "declaration": intent.to_dict(),
                "accepted": reason is None,
                "reason": reason or "source-bound direct physical connection verified",
            }
        )
        if reason is None:
            approved[(intent.owner_uuid, intent.conductor_uuid, intent.mask_side)] = intent
    inventory: dict[str, list[dict[str, Any]]] = {}
    result.aperture_inventory = inventory
    runs = _reinforce_runs(geometry.objects, reinforce_wires)
    # Issue #11294: resolve the wire records' declared hand-soldered lands
    # against the native design before measuring, so a verified one can
    # clear the ordinary pad-entry errors on its own opening below. Every
    # declaration, verified or not, is audited like an escape intent.
    solder_lands = _solder_lands(geometry, policy, uncertainty, reinforce_wires)
    result.intent_audit.extend(land.audit() for land in solder_lands)
    verified_lands = {land.pad_uuid: land for land in solder_lands if land.reason is None}
    # Issue #11472: the declared surface-soldered mask strips, resolved the
    # same way. A strip a reinforce run attributes is withdrawn below, once
    # the run's openings are known.
    surface_strip_list = _surface_strips(geometry, uncertainty, surface_strips)
    verified_strips = {
        strip.graphic_uuid: strip for strip in surface_strip_list if strip.reason is None
    }
    for side in ("F.Mask", "B.Mask"):
        layer = side.replace(".Mask", ".Cu")
        native = geometry.exported.layers.get(side)
        if native is None:
            continue
        openings = []
        for identity, item in geometry.objects.items():
            shape = item["layers_geometry"].get(side)
            if shape is None or shape.is_empty:
                continue
            if not shape.difference(native.buffer(uncertainty)).is_empty:
                result.reasons.append(
                    f"{identity}/{side}: object mask exceeds native plotted material"
                )
                result.coverage = "incomplete"
            # Intersect authoritative material with the error-bounded native
            # object footprint. This captures native plotting approximation
            # without inventing mask outside the exported layer.
            material = native.intersection(shape.buffer(uncertainty))
            openings.append(
                (
                    (identity,),
                    material,
                    item["kind"],
                    item["margin_mm"].get(side, 0),
                    item.get("margin_source", "native effective expansion"),
                )
            )
        covered = unary_union([entry[1] for entry in openings])
        residual = native.difference(covered)
        parts = list(residual.geoms) if hasattr(residual, "geoms") else [residual]
        components = list(native.geoms) if hasattr(native, "geoms") else [native]
        for part in parts:
            if part.is_empty:
                continue
            component = next((c for c in components if c.intersects(part)), None)
            contributors = tuple(
                sorted(
                    identity
                    for identity, item in geometry.objects.items()
                    if side in item["layers_geometry"]
                    and component is not None
                    and component.intersection(item["layers_geometry"][side]).area > 0
                )
            )
            if len(contributors) < 2:
                result.coverage = "incomplete"
                result.reasons.append(f"{side}: unattributed native mask region")
            # These UUIDs are contributors to the containing native component,
            # not a claim that one source owns the newly merged bridge.
            openings.append(
                (
                    contributors,
                    part,
                    "merged_region",
                    0,
                    "native merged region; containing-component contributors",
                )
            )
        # Issue #9315: attribute this side's openings to the reinforce runs
        # before measuring, so the run's own copper can be classified below.
        side_runs = [run for run in runs if run.mask_side == side]
        # Issue #9419: the opposite side's anchor flashes and end holes belong
        # to the run too (``pcb reinforce`` opens both sides at each anchor).
        far_runs = [run for run in runs if run.mask_side != side]
        run_by_uuid, run_strips = (
            _attribute_reinforce_openings(
                side_runs, openings, geometry.objects, uncertainty, far_runs
            )
            if side_runs or far_runs
            else ({}, {})
        )
        for strip in [v for v in verified_strips.values() if v.mask_side == side]:
            if strip.graphic_uuid in run_by_uuid:
                strip.fail(
                    f"graphic {strip.graphic_uuid} is already attributed to reinforce run "
                    f"{run_by_uuid[strip.graphic_uuid].label}"
                )
                del verified_strips[strip.graphic_uuid]
        # Every opening is measured against every object's copper on this layer.
        # That unindexed all-pairs scan is what dominates the check on a real
        # board (issue #8901): board 03 alone reaches ~149k shapely ``distance``
        # calls, and over 99% of them only prove the pair lies beyond
        # ``outer_limit``. A bounding-box index settles that proof without the
        # exact distance -- a copper whose envelope is further than the reach
        # from the opening's envelope cannot be nearer than the reach in truth,
        # which is precisely the ``continue`` below. Pairs the index rules out
        # are still counted in ``evaluated_pairs``, so the reported provenance
        # describes the same comparison set as before.
        outer_limit = (
            policy.warning_clearance_mm
            if policy.warning_clearance_mm is not None
            else policy.clearance_mm
        )
        reach = outer_limit + uncertainty
        conductors = []
        for identity, item in geometry.objects.items():
            copper = item["layers_geometry"].get(layer)
            if copper is None or copper.is_empty:
                continue
            conductors.append((identity, item, copper))
        conductor_ids = {entry[0] for entry in conductors}
        index = STRtree([entry[2] for entry in conductors]) if conductors else None
        endpoint_cache: dict[str, Any] = {}
        attributed_lands = {}
        measurement_starts = []
        for owners, opening, kind, margin, provenance in openings:
            measurement_starts.append(len(result.measurements))
            if index is None:
                continue
            # Only a single-owner, non-merged opening excludes its own UUID.
            excluded = owners[0] if kind != "merged_region" and len(owners) == 1 else None
            # Issue #11294: this opening is a declared land whose declaration
            # verified, so its same-net routing inside the contact is excused.
            solder_land = verified_lands.get(excluded) if excluded is not None else None
            # Issue #11472: this opening is a declared surface strip whose
            # declaration verified.
            surface_strip = verified_strips.get(excluded) if excluded is not None else None
            result.evaluated_pairs += len(conductors) - (
                1 if excluded is not None and excluded in conductor_ids else 0
            )
            candidates: list[int]
            if opening.is_empty:
                # ``bounds`` is undefined for an empty geometry; fall back to the
                # exact comparison rather than guessing at an envelope.
                candidates = list(range(len(conductors)))
            else:
                minx, miny, maxx, maxy = opening.bounds
                candidates = sorted(
                    index.query(box(minx - reach, miny - reach, maxx + reach, maxy + reach))
                )
            source_items = [geometry.objects[o] for o in owners]
            land = (
                _separate_mask_land(source_items[0], side, opening, candidates, conductors)
                if excluded is not None
                else None
            )
            owner_items = [land] if land is not None else source_items
            single_pad_owner = (
                kind != "merged_region"
                and len(owner_items) == 1
                and owner_items[0]["kind"].startswith("pad:")
            )
            owner_copper = None
            compound_land = None
            if single_pad_owner:
                owner_copper = owner_items[0]["layers_geometry"].get(layer)
                if land is None and owner_copper is not None and not owner_copper.is_empty:
                    owner_copper, compound_land = _compound_land_copper(
                        owner_items[0], excluded, side, layer, opening, candidates, conductors
                    )
            # The item whose shape decides eligibility: the resolved land
            # (separate aperture or enclosing compound pad), else the owner.
            land_item = land or compound_land
            eligibility_owner = land_item or (owner_items[0] if single_pad_owner else None)
            for position in candidates:
                identity, item, copper = conductors[position]
                if identity == excluded:
                    continue
                distance = opening.distance(copper)
                if distance > reach:
                    continue
                intersection = opening.intersection(copper)
                area = intersection.area
                certain_exposure = (
                    opening.buffer(-uncertainty).intersection(copper.buffer(-uncertainty)).area > 0
                )
                relation = "overlap" if area > 0 else "touching" if distance == 0 else "disjoint"
                if certain_exposure or distance < policy.clearance_mm - uncertainty:
                    disposition = "violation"
                elif distance > policy.clearance_mm + uncertainty:
                    disposition = "warning"
                else:
                    disposition = "uncertain"
                # Triage metadata (issue #9038): who owns the opening, what
                # copper is exposed, and whether the exposure is the pad's
                # own escape or an unrelated crossing. Never gates the
                # measurement itself -- the comparison set stays all objects.
                owner_nets = sorted({o["net"] for o in owner_items if o["net"]})
                conductor_net = item["net"] or None
                same_net = (
                    True
                    if conductor_net and conductor_net in owner_nets
                    else False
                    if conductor_net and owner_nets
                    else None
                )
                # Issue #8858: copper the opening exposes *beyond the owner
                # pad's own copper*. A same-net conductor joined to the pad
                # lies partly under the pad; that part is the pad's land, not
                # exposed trace. Recorded for every single-pad-owner overlap.
                beyond_owner = None
                if area > 0 and owner_copper is not None and not owner_copper.is_empty:
                    attributed_lands[owners[0]] = owner_items[0]
                    beyond_owner = intersection.difference(owner_copper).area
                trace_on_land = None
                outside_clearance = None
                if (
                    same_net
                    and item["kind"] == "segment"
                    and owner_copper is not None
                    and not owner_copper.is_empty
                ):
                    outside = copper.difference(owner_copper)
                    trace_on_land = outside.is_empty
                    if not trace_on_land:
                        outside_clearance = opening.distance(outside)
                beside_excess = None
                within_own_pad_failed_condition = None
                if (
                    disposition in ("violation", "uncertain")
                    and same_net
                    and (
                        land_item is None
                        or item is land_item
                        or not item["kind"].startswith("pad:")
                    )
                    and owner_copper is not None
                    and not owner_copper.is_empty
                ):
                    qualifies, beside_excess, failed_condition = _within_own_pad(
                        opening,
                        copper,
                        owner_copper,
                        eligibility_owner,
                        _entry_item(
                            identity,
                            item,
                            owner_copper,
                            conductors,
                            index,
                            uncertainty,
                            lambda merged, chain, _o=opening, _own=owner_copper, _it=eligibility_owner, _m=margin: (
                                _within_own_pad(
                                    _o,
                                    chain,
                                    _own,
                                    _it,
                                    merged,
                                    _m,
                                    policy.clearance_mm,
                                    uncertainty,
                                )[0]
                            ),
                            opening=opening,
                            band_reach=reach,
                        ),
                        margin,
                        policy.clearance_mm,
                        uncertainty,
                    )
                    if qualifies:
                        disposition = "within_own_pad"
                    else:
                        within_own_pad_failed_condition = failed_condition
                if (
                    disposition in ("violation", "uncertain")
                    and same_net
                    and kind != "merged_region"
                    and relation == "overlap"
                    and _same_footprint_pads(owner_items, item)
                ):
                    # Issue #9420: same-net pads of one footprint are its
                    # footprint's own pad stack, not routed copper.
                    disposition = "within_own_footprint"
                pour_spokes = pour_gap = pour_spoke = None
                if (
                    disposition in ("violation", "uncertain")
                    and same_net
                    and item["kind"] == "zone"
                    and owner_copper is not None
                    and not owner_copper.is_empty
                ):
                    # Issue #9284: a pad tied to its own pour by thermal
                    # spokes, the pour body beyond the examined band.
                    thermal, spokes, pour_excess, gap, spoke = _own_pour_thermal(
                        opening,
                        copper,
                        owner_copper,
                        eligibility_owner,
                        item,
                        margin,
                        outer_limit,
                        uncertainty,
                    )
                    if thermal:
                        disposition = "own_pour_thermal"
                        beside_excess = pour_excess
                        pour_spokes, pour_gap, pour_spoke = spokes, gap, spoke
                    elif _own_pour_solid(
                        opening,
                        copper,
                        owner_copper,
                        eligibility_owner,
                        item,
                        margin,
                        outer_limit,
                        uncertainty,
                    ):
                        # Issue #9436: a pad solid-connected to its own pour.
                        disposition = "own_pour_solid"
                intent = (
                    approved.get((owners[0], identity, side))
                    if len(owners) == 1 and kind != "merged_region"
                    else None
                )
                if intent:
                    disposition = "intentional"
                owner_ref = owner_items[0].get("pad_ref") if single_pad_owner else None
                own_pad_entry = None
                if same_net and single_pad_owner and item["kind"] in ("segment", "arc", "via"):
                    # Endpoint in or on the opening = the conductor terminates
                    # at its own pad (own-pad entry); otherwise it merely
                    # passes or bends through (pass-through). A via has no
                    # endpoint; its center stands in for one (docstring). A
                    # straight segment with authored ends is judged by them,
                    # heading-aware on the boundary (issue #11048).
                    if item["kind"] == "via":
                        endpoint = copper.centroid
                        own_pad_entry = bool(opening.intersects(endpoint))
                    elif item["kind"] == "segment" and item.get("endpoints_mm"):
                        own_pad_entry = _segment_own_pad_entry(opening, item["endpoints_mm"])
                    else:
                        endpoint = endpoint_cache.get(identity)
                        if endpoint is None:
                            ends = item.get("endpoints_mm")
                            endpoint = MultiPoint(ends) if ends else _conductor_endpoints(copper)
                            endpoint_cache[identity] = endpoint
                        own_pad_entry = (
                            bool(opening.intersects(endpoint)) if endpoint is not None else False
                        )
                # Issue #9315: copper that a reinforce wire run exposes on
                # purpose is not an error. The opening is attributed to its
                # sidecar record; the run's own track, anchor vias and
                # same-net pads on the run become info. Different-net copper,
                # and same-net copper off the run, keep their measured
                # verdict -- and the attributed opening names the owning net
                # and run either way, where the bare graphic carried none.
                attributed_run = next((run_by_uuid[u] for u in owners if u in run_by_uuid), None)
                owner_run = None
                if attributed_run is not None:
                    owner_run = attributed_run.label
                    owner_nets = [attributed_run.net]
                    same_net = (
                        True
                        if conductor_net == attributed_run.net
                        else False
                        if conductor_net
                        else None
                    )
                    if disposition in (
                        "violation",
                        "uncertain",
                        "warning",
                    ) and _conductor_on_reinforce_run(
                        attributed_run,
                        item,
                        copper,
                        opening,
                        run_strips.get(id(attributed_run)),
                        uncertainty,
                        kind,
                    ):
                        disposition = "within_reinforce_run"
                # Issue #11294: same-net routing a verified solder land's
                # opening exposes inside the declared contact is the land's
                # own surface, measured and kept at info. Different-net
                # copper, a pad, and copper outside the contact keep their
                # verdict, and the finding names the land and its run.
                owner_land = None
                if solder_land is not None:
                    owner_run = owner_run or solder_land.declaration.run
                    owner_land = solder_land.label
                    if (
                        disposition in ("violation", "uncertain", "warning")
                        and same_net
                        and relation == "overlap"
                        and item["kind"] in _SOLDER_LAND_CONDUCTOR_KINDS
                    ):
                        disposition = "within_solder_land"
                # Issue #11472: the verified strip's opening exposes its own
                # net's copper on purpose -- the two declared pads and the
                # routing between them -- measured and kept at info. The
                # opening names its owning net and strip either way, where the
                # bare graphic carried none; foreign-net copper, a third pad
                # and copper beside the strip keep their measured verdict.
                owner_strip = None
                if surface_strip is not None:
                    owner_strip = surface_strip.label
                    owner_nets = [surface_strip.net]
                    same_net = conductor_net == surface_strip.net if conductor_net else None
                    if (
                        disposition in ("violation", "uncertain", "warning")
                        and same_net
                        and relation == "overlap"
                        and (
                            item["kind"] in _SOLDER_LAND_CONDUCTOR_KINDS
                            or identity in surface_strip.pad_uuids
                        )
                    ):
                        disposition = "within_surface_strip"
                point = (
                    intersection.representative_point()
                    if area > 0
                    else nearest_points(opening, copper)[0]
                )
                result.measurements.append(
                    MaskCopperMeasurement(
                        owners,
                        identity,
                        side,
                        layer,
                        (point.x, point.y),
                        distance,
                        area,
                        relation,
                        disposition,
                        uncertainty,
                        kind,
                        margin < 0
                        and len(owners) == 1
                        and opening.area
                        < geometry.objects[owners[0]]["layers_geometry"]
                        .get(layer, GeometryCollection())
                        .area
                        - uncertainty * opening.length,
                        provenance,
                        intent.rationale if intent else None,
                        margin < 0,
                        owner_net=owner_nets[0] if len(owner_nets) == 1 else None,
                        owner_nets=tuple(owner_nets),
                        conductor_net=conductor_net,
                        conductor_kind=item["kind"],
                        same_net=same_net,
                        own_pad_entry=own_pad_entry,
                        owner_ref=owner_ref,
                        exposed_beyond_owner_mm2=beyond_owner,
                        beside_owner_excess_mm2=beside_excess,
                        trace_entirely_on_land=trace_on_land,
                        outside_land_trace_clearance_mm=outside_clearance,
                        within_own_pad_failed_condition=within_own_pad_failed_condition,
                        owner_run=owner_run,
                        owner_land=owner_land,
                        owner_strip=owner_strip,
                        pour_spokes=pour_spokes,
                        pour_relief_gap_mm=pour_gap,
                        pour_spoke_width_mm=pour_spoke,
                    )
                )
        measurement_starts.append(len(result.measurements))
        inventory[side] = opening_inventory(
            components,
            openings,
            geometry.objects,
            attributed_lands,
            layer if layer in geometry.exported.layers else None,
            measurement_starts,
        )
    result.intent_audit.extend(strip.audit() for strip in surface_strip_list)
    return result


def check_mask_to_copper(
    path, policy=None, intents=(), reinforce_wires=None, surface_strips=None, **native_options
):
    """Public immutable-source checker. Missing policy/native coverage never passes.

    ``reinforce_wires`` are the ``<board>.reinforcement.json`` records naming
    the board's reinforce runs (issue #9315); ``None`` loads the sidecar from
    ``<path>.reinforcement.json`` when it exists, so no caller plumbing is
    needed. ``surface_strips`` are the sidecar's declared surface-soldered mask
    strips (issue #11472), loaded the same way when ``None``.
    """
    if policy is None:
        return MaskCopperAssessment(
            reasons=["An explicit process-specific mask-to-copper policy is required"]
        )
    if reinforce_wires is None:
        from kicad_tools.pcb.reinforcement_sidecar import load_wires_if_present

        try:
            reinforce_wires = load_wires_if_present(Path(path))
        except Exception:  # pragma: no cover - contractually silent on bad files
            reinforce_wires = []
    if surface_strips is None:
        from kicad_tools.pcb.reinforcement_sidecar import load_surface_strips_if_present

        try:
            surface_strips = load_surface_strips_if_present(Path(path))
        except Exception:  # pragma: no cover - contractually silent on bad files
            surface_strips = []
    from .mask_copper_geometry import inspect_attributed_mask_geometry

    try:
        geometry = inspect_attributed_mask_geometry(path, **native_options)
        return assess_attributed_geometry(
            geometry, policy, intents, reinforce_wires, surface_strips
        )
    except Exception as exc:
        return MaskCopperAssessment(coverage="incomplete", policy=policy, reasons=[str(exc)])


@dataclass
class MaskCopperRequest:
    policy: MaskCopperPolicy | None = None
    intents: tuple[MaskEscapeIntent, ...] = ()
    native_options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path):
        import json
        from pathlib import Path

        from .mask_export_geometry import MaskExportOptions

        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict) or data.get("schema") != "kct.mask-copper-request.v1":
            raise ValueError("Expected kct.mask-copper-request.v1 schema")
        policy = MaskCopperPolicy(**data["policy"]) if data.get("policy") is not None else None
        intents = []
        for declaration in data.get("intents", []):
            declaration = dict(declaration)
            declaration["binding"] = MaskSourceBinding(**declaration["binding"])
            intents.append(MaskEscapeIntent(**declaration))
        native = dict(data.get("native", {}))
        allowed = {
            "native_command",
            "native_python_command",
            "options",
            "artifact_dir",
            "scratch_dir",
        }
        if set(native) - allowed:
            raise ValueError("Unknown native mask request options")
        for key in ("native_command", "native_python_command"):
            if key in native and (
                not isinstance(native[key], list)
                or not native[key]
                or any(not isinstance(p, str) or not p for p in native[key])
            ):
                raise ValueError(f"{key} must be a nonempty argument list")
        if "options" in native:
            native["options"] = MaskExportOptions(**native["options"])
        return cls(policy, tuple(intents), native)


def _opening_owner_label(measurement) -> str:
    """Human name for a measurement's mask opening (issue #9038).

    ``pad:<ref>/<num>`` when the owner pad's source identity is known,
    otherwise the opening kind with an eight-character UUID prefix, because
    that is the identity the ``items`` list carries.
    """
    if measurement.owner_ref:
        return f"pad:{measurement.owner_ref}"
    kind = measurement.opening_kind or "opening"
    if measurement.opening_uuids:
        return f"{kind}[{measurement.opening_uuids[0][:8]}]"
    return kind


def _solder_land_finding(entry: dict[str, Any]) -> tuple[str, str]:
    """``(severity, message)`` of the finding for one audited solder land (#11294).

    A verified land reports its evidence -- opening and unsupported area, the
    foreign-copper clearance from the wire envelope, the mask web, the paste
    and the tail checks -- at info, or at warning when that clearance sits
    in the policy's warning band. A rejected one names the condition that
    failed: an error for a board defect, a warning for a declaration the
    board does not bear out; either way the pad keeps its ordinary findings.
    """

    def mm2(value):
        return "unmeasured" if value is None else f"{value:.6g} mm²"

    def mm(value):
        return "unmeasured" if value is None else f"{value:.6g} mm"

    declaration = entry["declaration"]
    run = f" (reinforce run {declaration['run']})"
    layer = declaration.get("layer") or "outer layer"
    side = {"F.Cu": "F.Mask", "B.Cu": "B.Mask"}.get(layer, "that face")
    if not entry["accepted"]:
        message = (
            f"Declared solder land {entry['land']}{run} not verified: {entry['reason']}; "
            "its ordinary mask_to_copper findings stand"
        )
        return ("error" if entry["physical_defect"] else "warning"), message
    if entry["foreign_copper_clearance_mm"] is None:
        clearance = f"no copper of another net on {layer}"
    else:
        clearance = f"foreign copper clearance {mm(entry['foreign_copper_clearance_mm'])} from the wire envelope"
        if entry["foreign_copper_band"] == "warning":
            clearance += " (within the warning clearance)"
    web = (
        f"no other mask opening on {side}"
        if entry["mask_web_mm"] is None
        else f"mask web {mm(entry['mask_web_mm'])}"
    )
    parts = [
        f"Solder land {entry['land']}{run} verified",
        f"opening {mm2(entry['opening_area_mm2'])} within the declared contact",
        f"unsupported {mm2(entry['unsupported_area_mm2'])}",
        clearance,
        web,
        "paste-free" if entry["paste_free"] is True else "paste check unverified",
        "tail on land" if entry["tail_on_land"] is True else "tail check unverified",
    ]
    severity = "warning" if entry["foreign_copper_band"] == "warning" else "info"
    return severity, "; ".join(parts)


def _surface_strip_finding(entry: dict[str, Any]) -> tuple[str, str]:
    """``(severity, message)`` of the finding for one audited surface strip (#11472).

    A verified strip reports its evidence -- opening and unsupported area, the
    mask web -- at info. A rejected one names the condition that failed: an
    error for a board defect, a warning for a declaration or coverage that
    does not hold; either way every ``mask_to_copper`` finding stands.
    """

    def mm2(value):
        return "unmeasured" if value is None else f"{value:.6g} mm²"

    pads = " and ".join(entry["pads"]) or "its pads"
    if not entry["accepted"]:
        message = (
            f"Declared surface strip {entry['strip']} ({pads}) not verified: "
            f"{entry['reason']}; its ordinary mask_to_copper findings stand"
        )
        return ("error" if entry["physical_defect"] else "warning"), message
    web = (
        f"no other mask opening within {_STRIP_WEB_REACH_MM:g} mm"
        if entry["mask_web_mm"] is None
        else f"mask web {entry['mask_web_mm']:.6g} mm"
    )
    parts = [
        f"Surface strip {entry['strip']} on {entry['layer']} verified between {pads} "
        f"on net {entry['net']}",
        f"opening {mm2(entry['opening_area_mm2'])}",
        f"unsupported {mm2(entry['unsupported_area_mm2'])}",
        web,
        "no wire-anchor or ampacity credit",
    ]
    return "info", "; ".join(parts)


def assessment_results(assessment: MaskCopperAssessment) -> DRCResults:
    from .violations import DRCResults, DRCViolation

    result = DRCResults(
        mask_copper_assessments=[assessment],
        rules_checked=1,
        rules_checked_by_rule={"mask_to_copper": 1},
    )
    # Issue #8914: an assessment that could not run produces no measurements and
    # therefore no violations, which is indistinguishable from a board with no
    # exposure -- the shape of the #8914 report, where a rule-by-rule comparison
    # against JLCDFM read "mask_to_copper: 0 findings" for a check that may never
    # have executed.  ``coverage`` and ``reasons`` already reach the report and
    # the verdict (a default-applied run that cannot execute is ``incomplete``);
    # what was missing was a *finding* saying so.  Info severity, like
    # ``physical_copper_gap_incomplete``: missing coverage is not a board defect,
    # so it is always listed and never blocks.
    if assessment.coverage != "complete":
        result.add(
            DRCViolation(
                rule_id="mask_to_copper_incomplete",
                severity="info",
                message=(
                    f"Mask-to-copper coverage {assessment.coverage}: "
                    f"{'; '.join(assessment.reasons) or 'no reason recorded'} "
                    "(zero mask_to_copper findings below mean the check did not "
                    "run, not that the board is clean)"
                ),
            )
        )
    # Issue #9038: an incomplete assessment still measures, but its findings
    # are provisional -- the run's coverage may be incomplete for exactly the
    # regions that produced them. They are capped at warning (never error) and
    # the message says so, so an unfinished run cannot inflate the error count
    # the way the 1059-finding consumer report did.
    provisional = assessment.coverage != "complete"
    for index, measurement in enumerate(assessment.measurements):
        # ``within_own_pad`` (issue #8858): the opening exposes no copper
        # beyond the owner pad's own land, so there is no exposed trace to
        # report -- recorded at info, like a reviewed ``intentional`` escape.
        # ``within_reinforce_run`` (issue #9315): the opening exposes no
        # copper beyond what its reinforce run puts there on purpose.
        # ``own_pour_thermal`` (issue #9284): the only copper under mask
        # beside the opening is the pad's own thermal spokes.
        # ``own_pour_solid`` (issue #9436): the copper is the pour the pad is
        # solid-connected to; the fab reports nothing for that shape.
        # ``within_own_footprint`` (issue #9420): the opening and the
        # copper are same-net pads of one footprint -- its same-footprint pad exposure.
        # ``within_solder_land`` (issue #11294): the opening is a declared,
        # verified hand-soldered wire land, and the copper is its own
        # net's routing inside the declared contact.
        if measurement.disposition in (
            "intentional",
            "within_own_pad",
            "within_reinforce_run",
            "within_solder_land",
            "within_surface_strip",
            "own_pour_thermal",
            "own_pour_solid",
            "within_own_footprint",
        ):
            severity = "info"
        # Warning-disposition measurements and provisional (incomplete-run)
        # findings share the warning ceiling: neither may read as an error.
        elif measurement.disposition == "warning" or provisional:
            severity = "warning"
        else:
            severity = "error"
        parts = [f"Mask-to-copper {measurement.relation}: {measurement.disposition}"]
        if provisional:
            parts.append("provisional: coverage incomplete")
        parts.append(f"exposed area {measurement.exposed_area_mm2:.9g} mm²")
        if measurement.exposed_beyond_owner_mm2 is not None:
            parts.append(f"beyond owner pad copper {measurement.exposed_beyond_owner_mm2:.9g} mm²")
        # Issue #9269: print the deciding beside-pad excess, so a reader can
        # see why a non-zero "beyond owner pad copper" is excused.
        if measurement.beside_owner_excess_mm2 is not None:
            parts.append(f"beside owner excess {measurement.beside_owner_excess_mm2:.9g} mm²")
        if measurement.outside_land_trace_clearance_mm is not None:
            parts.append(
                f"outside-land trace clearance {measurement.outside_land_trace_clearance_mm:.9g} mm"
            )
        elif measurement.trace_entirely_on_land:
            parts.append("trace entirely on owner land")
        parts.append(f"assessment measurement {index}")
        parts.append(f"opening {_opening_owner_label(measurement)}")
        copper_desc = measurement.conductor_kind or "unknown copper"
        if measurement.conductor_net:
            parts.append(f"exposed copper {copper_desc} (net {measurement.conductor_net})")
        else:
            parts.append(f"exposed copper {copper_desc} (unnamed net)")
        if measurement.same_net is True:
            if measurement.own_pad_entry is True:
                parts.append("same-net own-pad entry")
            elif measurement.own_pad_entry is False:
                parts.append("same-net pass-through")
            else:
                parts.append("same-net")
        elif measurement.same_net is False:
            parts.append("different-net")
        # Issue #9315: a reinforce opening names the run that created it,
        # whether excused (within_reinforce_run) or still gated (copper the
        # run does not own inside its clearance band).
        if measurement.owner_run:
            parts.append(f"reinforce run {measurement.owner_run}")
        # Issue #11294: the finding names the declared land whose contact
        # the copper sits in, whether excused or still gated.
        if measurement.owner_land:
            parts.append(f"solder land {measurement.owner_land}")
        # Issue #11472: the declared surface strip whose opening this is.
        if measurement.owner_strip:
            parts.append(f"surface strip {measurement.owner_strip}")
        if measurement.pour_spokes is not None:
            parts.append(
                f"{measurement.pour_spokes} thermal spokes "
                f"(declared spoke {measurement.pour_spoke_width_mm:.9g} mm, "
                f"relief gap {measurement.pour_relief_gap_mm:.9g} mm)"
            )
        result.add(
            DRCViolation(
                rule_id="mask_to_copper",
                severity=severity,
                message="; ".join(parts),
                location=measurement.location_mm,
                layer=measurement.copper_layer,
                actual_value=measurement.clearance_mm,
                required_value=assessment.policy.clearance_mm if assessment.policy else None,
                items=(*measurement.opening_uuids, measurement.conductor_uuid),
                # Issue #8858: name the nets so the synthetic-fixture CI gates
                # can baseline findings by the net signature (#8957 model).
                # ``items`` are opening/conductor UUIDs, which every
                # board regeneration re-mints, so they cannot key an
                # identity allowance; owner + conductor net names are
                # stable across regenerations of the same recipe.
                # Issue #9374: carry *every* owner net, not just the sole-owner
                # one -- a merged region owned by pads on 2+ nets has
                # ``owner_net is None`` and would otherwise collapse to the
                # conductor net, matching a same-net allowance entry.
                nets=tuple(
                    sorted(
                        {
                            n
                            for n in (
                                measurement.owner_net,
                                *measurement.owner_nets,
                                measurement.conductor_net,
                            )
                            if n
                        }
                    )
                ),
            )
        )
    # Issue #11294: one finding per declared hand-soldered land. A verified
    # one is the inspection record at info; a declaration the board refutes
    # is an error when what failed is a board defect (opening, backing,
    # foreign copper, web, paste) and a warning when the declaration itself
    # does not hold (stale or ambiguous pad, wrong net or face, tail off the
    # land, unavailable measurement) -- nothing was cleared on it either way,
    # so the pad keeps its ordinary findings above.
    for entry in assessment.intent_audit:
        if entry.get("kind") != "solder_land":
            continue
        declaration = entry["declaration"]
        severity, message = _solder_land_finding(entry)
        result.add(
            DRCViolation(
                rule_id="mask_to_copper_solder_land",
                severity=severity,
                message=message,
                location=entry.get("location_mm"),
                layer=declaration.get("layer"),
                items=(entry["pad_uuid"],) if entry.get("pad_uuid") else (),
                nets=(declaration["net"],) if isinstance(declaration.get("net"), str) else (),
            )
        )
    # Issue #11472: one finding per declared surface strip -- the inspection
    # record at info when verified; an error when the board refutes it (a
    # misplaced, unbacked, bridged or foreign-exposing opening, disconnected
    # backing), a warning when the declaration or coverage does not hold.
    for entry in assessment.intent_audit:
        if entry.get("kind") != "surface_strip":
            continue
        severity, message = _surface_strip_finding(entry)
        result.add(
            DRCViolation(
                rule_id="mask_to_copper_surface_strip",
                severity=severity,
                message=message,
                location=entry.get("location_mm"),
                layer=entry.get("layer"),
                items=(entry["graphic_uuid"],) if entry.get("graphic_uuid") else (),
                nets=(entry["net"],) if isinstance(entry.get("net"), str) else (),
            )
        )
    if assessment.measurements:
        # Per-opening rollup (issue #9038): 1059 findings on one board read
        # triageably only once they collapse to the handful of openings that
        # produced them. Info, like the incomplete finding: never blocks.
        counts: dict[tuple[str, ...], int] = {}
        labels: dict[tuple[str, ...], str] = {}
        for measurement in assessment.measurements:
            key = tuple(measurement.opening_uuids)
            counts[key] = counts.get(key, 0) + 1
            labels.setdefault(key, _opening_owner_label(measurement))
        ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        shown = [f"{labels[key]} x{count}" for key, count in ordered[:5]]
        remaining = len(ordered) - len(shown)
        suffix = f" (+{remaining} more openings)" if remaining > 0 else ""
        result.add(
            DRCViolation(
                rule_id="mask_to_copper_openings",
                severity="info",
                message=(
                    f"Mask-to-copper: {len(assessment.measurements)} findings across "
                    f"{len(counts)} mask openings; per-opening: {', '.join(shown)}{suffix}"
                ),
            )
        )
    return result


# Interim constants (issue #8842) until the manufacturer threshold table of
# #8839 lands: JLCDFM's observed mask-opening-to-trace limits for JLCPCB.
_JLCPCB_MASK_COPPER_POLICY = MaskCopperPolicy(
    clearance_mm=0.09,
    source="JLCDFM mask-opening-exposing-trace observation (epic #8838)",
    process="jlcpcb",
    revision="interim-2026-11-12",
    warning_clearance_mm=0.15,
)


def default_request_for_manufacturer(manufacturer_id: str | None) -> MaskCopperRequest | None:
    """Default-on request for ``--mfr``; None when no cited policy exists.

    Mask expansion is not supplied here: the native geometry already carries
    the board's effective expansion.
    """
    if manufacturer_id and manufacturer_id.lower().startswith("jlcpcb"):
        return MaskCopperRequest(policy=_JLCPCB_MASK_COPPER_POLICY)
    return None
