"""Register creepage, isolation, and voltage-map commands."""

from kicad_tools.cli.format_options import add_format_flag


def _add_creepage_parser(subparsers) -> None:
    """Add creepage subcommand parser (HV surface-path audit, Issue #4327)."""
    creepage_parser = subparsers.add_parser(
        "creepage",
        help="HV creepage/clearance census (surface-path distance)",
    )
    creepage_parser.add_argument("pcb", help="Path to .kicad_pcb file")
    creepage_parser.add_argument(
        "--net-class",
        dest="net_class",
        default="HV",
        help="Net class to treat as the HV group (default: HV)",
    )
    creepage_parser.add_argument(
        "--net-class-map",
        dest="net_class_map",
        default=None,
        help=(
            "Path to a JSON sidecar mapping net names to NetClassRouting "
            "fields (parsed by net_class_map_from_dict); nets whose class "
            "name matches --net-class are the HV group.  Falls back to "
            "name-pattern classification for unmapped nets."
        ),
    )
    creepage_parser.add_argument(
        "--order-thickness-mm",
        type=float,
        metavar="MM",
        help="Nominal finished board thickness selected for purchase, in mm. "
        "Overrides requirements.manufacturing.order_thickness_mm in project.kct. "
        "A purchase value resolves conflicting PCB and stackup thicknesses for cross-face paths.",
    )
    creepage_parser.add_argument(
        "--min",
        type=float,
        default=None,
        help=(
            "Required minimum creepage (surface-path) distance in mm.  Manual "
            "override / phase-1 mode.  Optional when --standard is supplied; "
            "when BOTH are given the stricter (larger) of {manual, derived} "
            "governs per pair.  Provide either --standard or --min."
        ),
    )
    # Phase 2 (#4332): derive the required creepage/clearance from an IEC table.
    creepage_parser.add_argument(
        "--standard",
        choices=["iec60664", "iec62368"],
        default=None,
        help=(
            "Derive the required creepage (and clearance) from an IEC "
            "standard table instead of --min: iec60664 (IEC 60664-1 Table F.5 "
            "creepage; clearance = max of Table F.2 at the Table F.1 rated "
            "impulse voltage and Table F.8 at the steady-state peak) or "
            "iec62368 (IEC 62368-1 Table 17 / Table 14, same clearance "
            "derivation).  Requires --working-voltage and --pollution-degree.  "
            "Insulation type per --insulation (default basic), altitude "
            "<= 2000 m.  Engineering aid, NOT a certification."
        ),
    )
    creepage_parser.add_argument(
        "--pollution-degree",
        dest="pollution_degree",
        type=int,
        choices=[1, 2, 3],
        default=None,
        help=(
            "IEC pollution degree (1=sealed, 2=typical indoor/office FR-4, "
            "3=conductive pollution).  Required with --standard."
        ),
    )
    creepage_parser.add_argument(
        "--working-voltage",
        dest="working_voltage",
        type=float,
        default=None,
        help=(
            "RMS working voltage in volts.  Creepage keys on this RMS value "
            "directly (step-up to the next-higher tabulated row, never "
            "interpolated).  Clearance treats it as the line-to-neutral rated "
            "voltage: with --overvoltage-category it selects the rated impulse "
            "withstand voltage (Table F.1) that keys Table F.2, and its peak "
            "(RMS x sqrt(2), sinusoidal assumption) keys the steady-state "
            "Table F.8; the larger governs.  Required with --standard unless "
            "--voltage-map is supplied."
        ),
    )
    creepage_parser.add_argument(
        "--overvoltage-category",
        dest="overvoltage_category",
        choices=["I", "II", "III", "IV"],
        default="II",
        help=(
            "IEC 60664-1 overvoltage category for the clearance derivation "
            "(Table F.1 rated impulse voltage).  Default II -- equipment "
            "energised from the fixed mains installation.  Use I for circuits "
            "with transient protection / not directly mains-connected, III/IV "
            "for fixed-installation / origin-of-installation equipment."
        ),
    )
    creepage_parser.add_argument(
        "--rated-supply-voltage",
        dest="rated_supply_voltage",
        type=float,
        default=None,
        help=(
            "Line-to-neutral rated supply voltage in V RMS for the Table F.1 "
            "rated impulse withstand lookup (clearance).  When omitted, each "
            "pair's working voltage (or |dV| in --voltage-map mode) is used "
            "as a conservative fallback (provenance: pair_delta_v_fallback)."
        ),
    )
    creepage_parser.add_argument(
        "--recurring-peak-voltage",
        dest="recurring_peak_voltage",
        type=float,
        default=None,
        help=(
            "Recurring peak voltage in V peak for the Table F.8 steady-state "
            "clearance lookup.  When omitted, RMS x sqrt(2) is used as a "
            "sinusoidal fallback (provenance: rms_x_sqrt2_fallback).  Creepage "
            "still keys on the RMS working voltage / pair |dV|."
        ),
    )
    creepage_parser.add_argument(
        "--insulation",
        dest="insulation",
        choices=["basic", "supplementary", "reinforced"],
        default="basic",
        help=(
            "Insulation type the derived creepage/clearance must provide "
            "(IEC 60664-1 clause 5.2.5 / 6.2).  Default basic (230 V OVC II: "
            "1.5 mm); supplementary uses the same table values.  Opt in to "
            "reinforced for mains-to-SELV barriers: the Table F.1 rated impulse "
            "voltage steps up one preferred-series value before Table F.2 "
            "(230 V OVC II: 4000 V -> 3.0 mm) and creepage doubles."
        ),
    )
    # Per-net voltage model (#4371): derive the requirement per pair from |ΔV|.
    creepage_parser.add_argument(
        "--voltage-map",
        dest="voltage_map",
        default=None,
        help=(
            "Path to a JSON sidecar mapping net names to their RMS working "
            'potential (volts) about a common reference, e.g. {"/AC_LINE": 150, '
            '"/AC_NEUTRAL": 0, "/SCAP_POS": 90}.  With --standard, the required '
            "creepage/clearance is derived PER PAIR from |V_a - V_b| instead of "
            "one global --working-voltage: same-potential nets require ~0 and "
            "cross-domain pairs use their real difference.  Unmapped nets default "
            "to 0 V; the reserved key _edge_voltage sets the board-edge/earth "
            "reference (default 0 V); the reserved key _pair_bounds is a list of "
            '{"nets": [a, b], "max_dv": V, "why": "..."} device-bounded caps that '
            "can only LOWER that pair's |ΔV| (transitive pairs are the author's "
            "to declare; `kct voltage-map-merge` also generates them to restore "
            "scenario correlations, and max_dv: 0 declares 'always the same "
            "potential'); other _-prefixed keys (e.g. _comment) are "
            "ignored.  Potentials are worst-case DC-equivalent magnitudes -- AC "
            "phase is not modelled, so |ΔV| is conservative for in-phase nets.  "
            "Authoring one map per operating scenario?  Merge them into a single "
            "envelope map with `kct voltage-map-merge a.json b.json -o env.json` "
            "instead of hand-writing ranges + _pair_bounds (issue #9582).  "
            "Requires --standard (and --pollution-degree)."
        ),
    )
    creepage_parser.add_argument(
        "--open-shunt-faults",
        metavar="FILE",
        help="Check declared open-element polarities of four-terminal shunts against their "
        "schematic, routed copper and comparison nets. Requires --standard and "
        "--pollution-degree. The creepage CLI reference documents the JSON format.",
    )
    # Voltage-derived census membership (issue #4401): a high-|V| net whose
    # routing class is not HV must still enter the census.
    creepage_parser.add_argument(
        "--census-threshold",
        dest="census_threshold",
        type=float,
        default=30.0,
        help=(
            "Voltage threshold (volts) for voltage-derived HV census membership. "
            "Only takes effect with --voltage-map: any net whose mapped potential "
            "differs from the board-edge reference (_edge_voltage) by at least "
            "this many volts is added to the HV census, in UNION with the "
            "class-based/name-pattern selection.  This pulls a high-|V| net "
            "carrying a non-HV routing class (e.g. a 150 V gate-drive net classed "
            "Digital) into the audit instead of silently excluding it.  Default "
            "30.0 -- aligned with optimize-placement --hv-threshold."
        ),
    )
    creepage_parser.add_argument(
        "--material-group",
        dest="material_group",
        choices=["I", "II", "IIIa", "IIIb"],
        default="IIIa",
        help=(
            "Insulation material group by CTI (I: CTI>=600, II: 400<=CTI<600, "
            "IIIa: 175<=CTI<400, IIIb: 100<=CTI<175).  Default IIIa -- the "
            "conservative assumption for common FR-4."
        ),
    )
    # Same-footprint waiver (#4403): pairs whose binding gap is between two pads
    # of ONE footprint are component pin-pitch (functional insulation governed
    # by the component's own rating, not board creepage tables).  Off by default
    # -- when set, such pairs stay listed (annotated WAIVED) but drop out of the
    # exit-code gate so board-level defects are no longer buried.  This is a
    # STANDALONE-CLI opt-in only: it never relaxes the ``kct audit``
    # manufacturing-readiness gate (which keys off the raw, un-waived result).
    creepage_parser.add_argument(
        "--witness",
        dest="witness",
        action="store_true",
        help=(
            "Add a Witness column to the table: the A-side closest point (x,y in "
            "board mm) and the items on each side (pad REF.pin, or "
            "segment/via/zone:<uuid>, Edge.Cuts), so a failing pair can be located "
            "in KiCad.  JSON always carries a 'witness' object per row.  Points "
            "are straight-line closest points: for slot-detour rows (creepage > "
            "clearance) they mark the clearance gap, not the detour path."
        ),
    )
    creepage_parser.add_argument(
        "--waive-same-footprint",
        dest="waive_same_footprint",
        action="store_true",
        help=(
            "Exclude same-footprint pad pairs (component-internal spacing) from "
            "the exit-code gate.  They remain listed (annotated WAIVED) as "
            "component-rating residuals -- qualify them at the component, not the "
            "layout.  A waived same-footprint row is NOT evidence the pair has no "
            "board-level exposure: such pairs also get a separate board row "
            "(#8232) that this flag never waives.  Does NOT affect the kct audit "
            "manufacturing-readiness gate."
        ),
    )
    # Attach-zone waiver (#8028): the census-side counterpart of the router's
    # #4506 rated-footprint exemption.  Zones come from the same
    # build_attach_zones() the router uses.  Per-witness: a pair is waived only
    # if the copper outside the zone still passes.
    creepage_parser.add_argument(
        "--waive-attach-zone",
        dest="waive_attach_zone",
        action="store_true",
        help=(
            "Waive pairs whose binding gap lies inside a rated-footprint attach "
            "zone (the same zone kct route --voltage-map exempts, #4506) AND "
            "whose residual -- the pair re-measured with the zone's copper "
            "clipped away -- still clears the requirement; a failing residual "
            "keeps the pair FAIL.  Waived rows stay listed (relationship "
            "attach_zone, WAIVED).  Off by default; does NOT affect the kct "
            "audit manufacturing-readiness gate."
        ),
    )
    # Scoped per-pad-pair exceptions (#10317): a reviewed, component-bound
    # alternative to the all-footprint waiver.  One footprint + one unordered
    # pad pair + one metric + a reason; everything else keeps failing.
    creepage_parser.add_argument(
        "--exceptions",
        dest="exceptions",
        default=None,
        metavar="PATH",
        help=(
            "Path to a JSON file of reviewed per-pad-pair exceptions: "
            '{"exceptions": [{"footprint": "R1", "pads": [1, 2], "metric": '
            '"creepage", "reason": "why a reviewer accepted it"}]}.  Each '
            "entry waives ONE metric (creepage or clearance) on ONE pad pair "
            "of ONE named component: the other metric on the same pads, every "
            "other package on the same nets (even when its gap is the closest "
            "or ties), every other pad pair and every board-level approach "
            "keep gating.  For affected net pairs the census reports each pad "
            "pair as its own row (footprint, pads, exception, reason in table "
            "and JSON) instead of the collapsed minimum, and the raw "
            "measurements/verdicts stay in the JSON.  The exit code follows "
            "the waiver-aware gate: exit 0 only when every un-waived metric "
            "clears. Invalid or ambiguous selectors are errors. A valid selector "
            "outside the audited pairs produces a warning and waives nothing. Composes with "
            "--waive-same-footprint; does NOT affect the kct audit gate."
        ),
    )
    # Selected-pair diagnostic (#10342): measure only the named pairs.
    creepage_parser.add_argument(
        "--pair",
        dest="pairs",
        nargs=2,
        action="append",
        metavar=("NET_A", "NET_B"),
        default=None,
        help=(
            "Measure this unordered pair (repeatable). Use '<board edge>' as an endpoint "
            "to compare copper with Edge.Cuts at the configured edge voltage. "
            "Neither conductor needs to be HV. Combine with --voltage-map: a selected "
            "net absent from the map is reported as unmeasurable (an explicit 0 is "
            "valid).  Unknown nets and pairs with no measurable path are named and "
            "exit non-zero, as does a measured violation.  Table and JSON output are "
            "marked as a limited diagnostic -- not a complete census and not release "
            "evidence; omit --pair for the full board (as kct audit / readiness do)."
        ),
    )
    creepage_parser.add_argument(
        "--pair-groups",
        metavar="FILE",
        action="append",
        help=(
            'JSON selection, e.g. {"groups":{"line":["L1","L2"],"controls":["GND"]},'
            '"comparisons":[["line","controls"]]}. Each comparison measures every distinct '
            "net pair across its two groups. Repeatable and combinable with --pair. "
            "Results use the same limited diagnostic and per-pair voltage validation as --pair."
        ),
    )
    creepage_parser.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        help=(
            "Output format (default: table).  JSON carries two verdicts (#4687): "
            "'passed' is the raw, waiver-blind result (what kct audit uses), "
            "while 'gate_passed' honors --waive-same-footprint / --waive-attach-zone and is what the "
            "exit code follows -- CI consumers should key on 'gate_passed'."
        ),
    )
    # Routed-edge tolerance (Issue #10929): screen conductor-to-edge rows
    # against the external profile contracted inward by the fab's published
    # outline tolerance for the ordered process.
    creepage_parser.add_argument(
        "--mfr",
        dest="mfr",
        default=None,
        help=(
            "Manufacturer profile whose published outline tolerances the "
            "--outline-process screen reads (e.g. jlcpcb, jlcpcb-tier1). Default: the "
            "board's project.kct requirements.manufacturing.target_fab, else jlcpcb."
        ),
    )
    creepage_parser.add_argument(
        "--outline-process",
        dest="outline_process",
        choices=["cnc_regular", "cnc_precision", "vcut"],
        default=None,
        help=(
            "Ordered board-outline process to screen against (Issue #10929). The "
            "fabricator's published overall-dimension tolerance for that process is "
            "applied as an inward displacement of the external Edge.Cuts profile "
            "(JLCPCB: cnc_regular 0.2 mm, cnc_precision 0.1 mm, vcut 0.4 mm; a "
            "screening assumption, not a registration spec), and every "
            "conductor-to-edge row must clear its requirement at both the artwork "
            "and the contracted outline. Internal slots and cutouts stay at artwork "
            "geometry; unclosed linework fails closed. Off by default: also activated "
            "when project.kct declares requirements.manufacturing.outline_process or "
            "copper_to_profile_registration_mm (a documented registration guarantee "
            "that supersedes the published tolerance). JSON reports the artwork "
            "measurement, artwork_margin_mm / artwork_pass and a contracted_perimeter "
            "block per edge row, plus the resolved 'outline' provenance."
        ),
    )
    # Assembly package-lead air clearance (Issue #11438): the fitted
    # component's exposed leads, screened apart from the PCB copper census.
    creepage_parser.add_argument(
        "--assembly-clearance",
        dest="assembly_clearance",
        action="store_true",
        help=(
            "Add a separate assembly_clearance result: the through-air distance "
            "between the exposed lead solids of every component whose pads bridge "
            "an audited net pair, next to the unchanged PCB copper census. Pin "
            "solids come from a reviewed package-lead declaration (--package-leads "
            "or <board>.package-leads.json, which also activates this on its own); "
            "a component with no trustworthy pin-to-solid mapping is reported "
            "'unassessed' with a reason, never as a pass. An assessed pin pair "
            "below its applicable clearance (the derived required_clearance_mm, "
            "else --min) fails the run even when every PCB copper row clears and "
            "even under --waive-same-footprint. JSON gains 'board_passed' and "
            "'assembly_clearance'; an unassessed component leaves board_passed "
            "true so a verified board stays distinguishable from an unassessed "
            "termination. Molded-package surface creepage needs separate evidence."
        ),
    )
    creepage_parser.add_argument(
        "--package-leads",
        dest="package_leads",
        default=None,
        metavar="PATH",
        help=(
            "Path to a JSON package-lead declaration: "
            '{"version": 1, "packages": [{"references": ["Q1"], "model": '
            '"${KIPRJMOD}/to247_leads.step", "geometry_basis": "nominal_step", '
            '"source": "datasheet citation", "pin_solids": {"1": "pin1", "2": '
            '["pin2_shoulder", "pin2_shank"]}}]}. Each pin names the STEP solid(s) '
            "belonging exclusively to it; geometry_basis is nominal_step or "
            "manufacturer_min. Implies --assembly-clearance. The same file is "
            "picked up automatically as <board>.package-leads.json beside the "
            "board. Malformed declarations, and selectors naming a footprint, pad "
            "or STEP solid that does not exist, fail closed (exit 1)."
        ),
    )


def _add_creepage_export_rules_parser(subparsers) -> None:
    """Add creepage-export-rules parser (referee-enforceable HV rule export, #4508).

    A NEW SIBLING top-level command (NOT a subcommand of the flat ``kct creepage
    <pcb>`` census): emits voltage-domain netclasses into ``<project>.kicad_pro``
    and pairwise clearance ``(rule ...)`` clauses into ``<project>.kicad_dru`` so
    ``kicad-cli pcb drc`` can independently confirm the pairwise HV<->LV creepage
    requirement.
    """
    p = subparsers.add_parser(
        "creepage-export-rules",
        help=(
            "Export voltage-domain netclasses + pairwise HV clearance (rule) "
            "clauses so kicad-cli DRC enforces creepage (Issue #4508)"
        ),
    )
    p.add_argument("project", help="Path to the .kicad_pro project file")
    p.add_argument(
        "--pcb",
        dest="pcb",
        default=None,
        help=(
            "Path to the .kicad_pcb board (nets + footprints).  Defaults to the "
            "project's sibling <project>.kicad_pcb."
        ),
    )
    p.add_argument(
        "--voltage-map",
        dest="voltage_map",
        default=None,
        help=(
            "Path to a JSON sidecar mapping net names to their RMS working "
            "potential (volts), same format as `kct creepage --voltage-map`.  "
            "Without it the command is a clean no-op (nothing written).  "
            "Multiple operating scenarios?  Pre-merge them into one envelope "
            "map with `kct voltage-map-merge a.json b.json -o env.json` "
            "(issue #9582)."
        ),
    )
    p.add_argument(
        "--standard",
        choices=["iec60664", "iec62368"],
        default="iec60664",
        help="Creepage standard for the derived per-pair minima (default: iec60664).",
    )
    p.add_argument(
        "--pollution-degree",
        dest="pollution_degree",
        type=int,
        choices=[1, 2, 3],
        default=2,
        help="IEC pollution degree (default: 2, typical indoor/office FR-4).",
    )
    p.add_argument(
        "--material-group",
        dest="material_group",
        choices=["I", "II", "IIIa", "IIIb"],
        default="IIIa",
        help="Insulation material group by CTI (default: IIIa, conservative FR-4).",
    )
    p.add_argument(
        "--hv-threshold",
        dest="hv_threshold",
        type=float,
        default=30.0,
        help=(
            "Minimum |dV| (volts) for a domain pair to receive a pairwise rule "
            "(default 30.0 -- aligned with the census/placement HV threshold)."
        ),
    )
    p.add_argument(
        "--dru-floor",
        dest="dru_floor",
        type=float,
        default=None,
        help=(
            "Board-wide DRU clearance floor (mm).  Domain pairs at/below this "
            "require nothing extra (no rule).  Defaults to the project's "
            "min_clearance, else 0.2mm."
        ),
    )
    p.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Print the derived netclasses + rules without writing any files.",
    )
    add_format_flag(p)


def _add_creepage_coverage_parser(subparsers) -> None:
    """Add creepage-coverage parser (coverage preflight for a grouped review, #10909).

    A NEW SIBLING top-level command (like ``creepage-export-rules``): the flat
    ``kct creepage <pcb>`` census takes a board as its first positional, so it
    cannot grow subcommands without breaking its documented invocation.  The
    command measures nothing; it lists the changed-copper nets of a board
    revision and the changed-net/peer pairs a ``--pair-groups`` selection
    never requests.
    """
    p = subparsers.add_parser(
        "creepage-coverage",
        help=(
            "Coverage preflight for a grouped creepage review of a board revision: "
            "changed-copper nets and the changed-net/peer pairs a --pair-groups "
            "selection never requests (Issue #10909)"
        ),
    )
    p.add_argument(
        "old",
        metavar="OLD",
        help="Board before the revision: a .kicad_pcb path or a git REV:path spec",
    )
    p.add_argument(
        "new",
        metavar="NEW",
        help="Board after the revision: a .kicad_pcb path or a git REV:path spec",
    )
    p.add_argument(
        "--peers",
        metavar="FILE",
        action="append",
        required=True,
        help=(
            "Required-peer declaration, repeatable: a JSON object mapping group name "
            'to a list of net names, e.g. {"storage": ["/CHG", "/SRC_NEG"], "line": '
            '["/FUSED_LINE"], "edge": ["<board edge>"]}. Every changed-copper net must '
            "be compared with every member (itself excepted); <board edge> names the "
            "board outline. A --pair-groups file is accepted too: its groups are the "
            "peers and its comparisons are ignored."
        ),
    )
    p.add_argument(
        "--pair-groups",
        metavar="FILE",
        action="append",
        help=(
            "The selection under review, in the `kct creepage --pair-groups` format "
            "(repeatable). Its expanded comparisons, plus any --pair, are what the "
            "required pairs are checked against."
        ),
    )
    p.add_argument(
        "--pair",
        dest="pairs",
        nargs=2,
        action="append",
        metavar=("NET_A", "NET_B"),
        default=None,
        help="Explicit pair of the selection (repeatable), as in `kct creepage --pair`.",
    )
    p.add_argument(
        "--state",
        action="append",
        default=[],
        metavar="NAME=VOLTAGE_MAP.json",
        help=(
            "Selected operating state, repeatable: a `kct creepage --voltage-map` file "
            "in which every endpoint of a requested pair must have a potential. A "
            "requested pair whose net is absent from a state is missing_voltage in "
            "that state; without --state no potential is checked."
        ),
    )
    p.add_argument(
        "--fail-on-missing",
        dest="fail_on_missing",
        action="store_true",
        help=(
            "Exit 2 when any required pair is missing (for CI). Default exits 0, so an "
            "intentional partial screen keeps working; the report is identical either way."
        ),
    )
    add_format_flag(
        p,
        help_text=(
            "Output format (default: text).  json emits one JSON document on stdout "
            "with changed_nets, required_pairs and missing_pairs "
            '(errors surface as {"error": ...}, exit codes unchanged)'
        ),
    )


def _add_creepage_compare_parser(subparsers) -> None:
    """Add creepage-compare parser (before/after diff of two saved reports, #11268).

    A NEW SIBLING top-level command (like ``creepage-coverage``): the flat
    ``kct creepage <pcb>`` census takes a board as its first positional, so it
    cannot grow subcommands without breaking its documented invocation.  The
    command reads two ``kct creepage --format json`` documents and nothing
    else -- no board, no re-measurement -- and lists the pairs a revision
    resolved, made fail or pushed further under their requirement.
    """
    p = subparsers.add_parser(
        "creepage-compare",
        help=(
            "Compare two saved `kct creepage --format json` reports of a board "
            "revision: resolved, newly failing and worsened pairs per metric "
            "(Issue #11268)"
        ),
    )
    p.add_argument(
        "before",
        metavar="BEFORE",
        help="Census report of the board before the revision (kct creepage --format json)",
    )
    p.add_argument(
        "after",
        metavar="AFTER",
        help="Census report of the board after the revision (kct creepage --format json)",
    )
    p.add_argument(
        "--fail-on-unavailable",
        dest="fail_on_unavailable",
        action="store_true",
        help=(
            "Exit 2 when any comparison is unavailable (differing standard, voltage "
            "map, requirement or scope). Default exits 0 on unavailable comparisons "
            "alone, so a partial comparison keeps working; the report is identical "
            "either way."
        ),
    )
    add_format_flag(
        p,
        help_text=(
            "Output format (default: text).  json emits one JSON document on stdout "
            "with comparable, scope, a creepage and a clearance block (resolved, "
            "newly_failing, worsened, improved, unavailable) and regression "
            '(errors surface as {"error": ...}, exit codes unchanged)'
        ),
    )


def _add_converter_isolation_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "converter-isolation",
        help="Check a fitted converter's working-voltage evidence across its pin groups",
        description="Report instantaneous pin-pair peaks, declared working stress, continuous "
        "ratings and timed withstand evidence for each declared isolation boundary.",
    )
    p.add_argument("pcb", help="Board with the fitted converter's MPN and pad nets")
    p.add_argument(
        "declaration", help="JSON with converters, named scenario map paths and parts keyed by MPN"
    )
    add_format_flag(p)


def _add_voltage_map_merge_parser(subparsers) -> None:
    """Add voltage-map-merge parser (multi-scenario envelope map, #9582).

    A NEW sibling top-level command: merges two or more per-scenario voltage
    maps (one per operating mode of the board) into a single envelope map --
    per-net ``{min, max}`` spans plus generated ``_pair_bounds`` entries
    restoring each pair's worst per-scenario |dV| -- accepted unchanged by the
    interval-aware ``--voltage-map`` consumers.  ``kct route``/``kct pcb``
    collapse ranges to one signed endpoint (#4411) and can understate a
    sign-flipping pair; the command warns on stderr when its output has such
    pairs (and carries them in the ``--format json`` document).
    """
    p = subparsers.add_parser(
        "voltage-map-merge",
        help=(
            "Merge two or more per-scenario voltage maps into one envelope map "
            "for the interval-aware --voltage-map consumers (Issue #9582)"
        ),
    )
    p.add_argument(
        "inputs",
        nargs="+",
        metavar="SCENARIO",
        help="Path to a per-scenario voltage-map JSON sidecar (two or more)",
    )
    p.add_argument(
        "-o",
        "--output",
        required=True,
        help="Path to write the merged envelope map JSON",
    )
    add_format_flag(
        p,
        help_text=(
            "Output format (default: text).  json emits one JSON document on "
            "stdout with the merge summary and the route-understated pairs "
            '(errors surface as {"error": ...}, exit codes unchanged)'
        ),
    )
