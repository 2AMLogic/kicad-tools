"""Argument parsers for models, ecosystem, agent-guide, and skills."""

from kicad_tools.cli.format_options import add_format_flag


def _add_models_parser(subparsers) -> None:
    """Add the ``models`` parent-subaction parser (Issue #7683)."""
    models_parser = subparsers.add_parser(
        "models",
        help="Manage the pinned subset of KiCad's stock 3D models; generate missing bodies",
        description=(
            "Fetch and verify the pinned, sha256-checked subset of the KiCad "
            "3D model library that the pinned toolchain resolves "
            "${KICAD10_3DMODEL_DIR} against."
        ),
    )
    models_subparsers = models_parser.add_subparsers(dest="models_command", help="Models commands")
    models_sync = models_subparsers.add_parser(
        "sync",
        help="Download and verify the pinned model subset",
    )
    models_sync.add_argument(
        "--sparse",
        action="store_true",
        help="Fetch only the manifest's files (the only mode; accepted for clarity)",
    )
    add_format_flag(models_sync, dest="models_format")
    models_status = models_subparsers.add_parser(
        "status",
        help="Report whether the local cache holds the full verified subset",
    )
    add_format_flag(models_status, dest="models_format")
    _add_models_generate_parser(models_subparsers)


def _add_models_generate_parser(models_subparsers) -> None:
    """``kct models generate`` / ``kct models families`` (Issue #7687)."""
    gen = models_subparsers.add_parser(
        "generate",
        help="Generate a STEP body for a footprint from a parametric family",
        description=(
            "Derive a 3D body from a footprint's fab/courtyard outline and pad field "
            "plus parameters, and write it as STEP with a provenance sidecar. "
            "Families need the optional CadQuery extra (pip install "
            "'kicad-tools[models]'); --placeholder writes a courtyard box with no "
            "extra, which the coverage audit still counts as a gap."
        ),
    )
    gen.add_argument(
        "models_target",
        metavar="LIB_ID_OR_FAMILY",
        help="Footprint lib_id (Library:Name) or a family name (see: kct models families)",
    )
    gen.add_argument(
        "--param",
        "--params",
        dest="models_params",
        action="append",
        metavar="KEY=VALUE[,KEY=VALUE]",
        help="Family parameter in mm (repeatable), e.g. --param H=5.0",
    )
    gen.add_argument("--family", dest="models_family", help="Force a family for the lib_id")
    gen.add_argument(
        "--footprint",
        dest="models_footprint",
        metavar="FILE",
        help="Read the footprint from this .kicad_mod instead of the KiCad libraries",
    )
    gen.add_argument(
        "--pcb",
        dest="models_pcb",
        metavar="BOARD",
        help="Read the footprint as placed on this .kicad_pcb (custom libraries work)",
    )
    gen.add_argument("--ref", dest="models_ref", help="Reference designator on --pcb (e.g. L1)")
    gen.add_argument(
        "--placeholder",
        dest="models_placeholder",
        action="store_true",
        help="Courtyard-extruded box, no extra needed; audited as 'placeholder'",
    )
    gen.add_argument(
        "-o",
        "--out",
        dest="models_out",
        metavar="DIR",
        help="Output directory (default: ~/.cache/kicad-tools/generated-3d or $KCT_GENERATED_3D_DIR)",
    )
    gen.add_argument(
        "--name", dest="models_name", help="Output file stem (default: footprint name)"
    )
    gen.add_argument(
        "--register",
        dest="models_register",
        action="store_true",
        help="Record lib_id -> file in <out>/local_models.json",
    )
    gen.add_argument(
        "--attach",
        dest="models_attach",
        action="store_true",
        help="Write into <pcb dir>/3dshapes, register, and attach the body to --pcb",
    )
    gen.add_argument(
        "--backend",
        dest="models_backend",
        choices=["builtin", "kicad-library-tools"],
        default="builtin",
        help=(
            "builtin = kicad-tools families (default); kicad-library-tools = run "
            "KiCad's GPL generator as an external subprocess (--bridge-cmd)"
        ),
    )
    gen.add_argument(
        "--bridge-cmd",
        dest="models_bridge_cmd",
        metavar="TEMPLATE",
        help=(
            "Command template for --backend kicad-library-tools, with {target}, "
            "{out_dir} and {params_json} (default: $KCT_KICAD_LIBRARY_TOOLS_CMD)"
        ),
    )
    add_format_flag(gen, dest="models_format")

    fams = models_subparsers.add_parser(
        "families",
        help="List the parametric families and their parameters",
    )
    add_format_flag(fams, dest="models_format")


def _add_ecosystem_parser(subparsers) -> None:
    """Add the ecosystem parent-subaction parser (Issue #5839)."""
    ecosystem_parser = subparsers.add_parser(
        "ecosystem",
        help="Where kicad-tools sits among related projects",
        description=(
            "Query the packaged ecosystem registry: which projects produce the "
            "files we consume, which overlap our surface, whose license forbids "
            "code reuse, and what we concluded when we evaluated them. Answers "
            '"have we already looked at X?" without grepping docs/.'
        ),
    )
    ecosystem_subparsers = ecosystem_parser.add_subparsers(
        dest="ecosystem_command", help="Ecosystem commands"
    )

    # ecosystem list
    eco_list = ecosystem_subparsers.add_parser(
        "list",
        help="List tracked projects, optionally filtered",
    )
    eco_list.add_argument(
        "--category",
        dest="ecosystem_category",
        help=(
            "Filter by category: autorouter, design-as-code, agent-interface, "
            "fabrication, bindings, benchmark"
        ),
    )
    eco_list.add_argument(
        "--relation",
        dest="ecosystem_relation",
        help="Filter by relation: upstream, peer, downstream, reference",
    )
    eco_list.add_argument(
        "--verdict",
        dest="ecosystem_verdict",
        help=(
            "Filter by verdict: complementary, benchmarked, ideas-adopted, "
            "evaluated-not-adopted, watch"
        ),
    )
    eco_list.add_argument(
        "--license-compat",
        dest="ecosystem_license_compat",
        help=(
            "Filter by code-reuse compatibility: mit-clean, "
            "permissive-ideas-only, copyleft-ideas-only, unlicensed, cloud-service"
        ),
    )
    add_format_flag(eco_list, dest="ecosystem_format")

    # ecosystem show
    eco_show = ecosystem_subparsers.add_parser(
        "show",
        help="Show one project in full, with our verdict and evaluation notes",
    )
    # Positional: argparse forbids an explicit dest here, so the argument is
    # named for the dest the handler reads and metavar carries the display.
    eco_show.add_argument(
        "ecosystem_project_id",
        metavar="PROJECT_ID",
        help="Registry id, e.g. kicadroutingtools (see: kct ecosystem list)",
    )
    add_format_flag(eco_show, dest="ecosystem_format")

    # ecosystem where-we-sit
    eco_where = ecosystem_subparsers.add_parser(
        "where-we-sit",
        help="Print our invariants, non-goals and the neighbour map",
    )
    add_format_flag(eco_where, dest="ecosystem_format")


def _add_agent_guide_parser(subparsers) -> None:
    """Add the ``agent-guide`` parser (Issue #5960)."""
    from kicad_tools.agent_surfaces import HARNESSES

    guide = subparsers.add_parser(
        "agent-guide",
        help="Print the harness-neutral primer for agents using kct",
        description=(
            "Print the agent primer shipped in the kicad-tools wheel: the core "
            "workflow, the --format json contract, the two-engine sign-off rule, "
            "harness setup and common pitfalls. --harness fills in that "
            "harness's skill invocation examples; without it, every harness's "
            "examples are listed."
        ),
    )
    guide.add_argument(
        "--harness",
        dest="agent_guide_harness",
        choices=list(HARNESSES),
        default=None,
        help="Show skill invocation examples for this harness only",
    )
    add_format_flag(
        guide,
        dest="agent_guide_format",
        help_text=(
            "Output format (default: %(default)s). json emits "
            '{"version", "harness", "sections": [{"title", "body"}]}'
        ),
    )


def _add_skills_parser(subparsers) -> None:
    """Add the ``skills`` parent-subaction parser (Issue #5950)."""
    from kicad_tools.agent_skills import DEFAULT_HARNESS, LAYOUTS

    skills_parser = subparsers.add_parser(
        "skills",
        help="Install the packaged kct agent skills into a project or user dir",
        description=(
            "Manage the kct agent skills shipped inside the kicad-tools wheel. "
            "`kct skills install` renders them for one agent harness and writes "
            "them where that harness looks (Claude Code: .claude/commands/kct/, "
            "Codex: .agents/skills/, opencode: .opencode/commands/kct/). "
            "`kct skills locate` prints where the installed copy is: the "
            "project's own set, else the user-level install."
        ),
    )
    skills_subparsers = skills_parser.add_subparsers(dest="skills_command", help="Skills commands")

    install = skills_subparsers.add_parser(
        "install",
        help="Write (or --list / --check) the packaged kct skills",
        description=(
            "Render the packaged kct skills for --harness and write them under "
            "the target directory. Re-running is idempotent. --list and --check "
            "only read."
        ),
    )
    install.add_argument(
        "--harness",
        dest="skills_harness",
        choices=list(LAYOUTS),
        default=DEFAULT_HARNESS,
        help=(
            "Agent harness to render for (default: %(default)s). claude-code "
            "writes kct/<name>.md; codex writes kct-<name>/SKILL.md; opencode "
            "writes kct/<name>.md commands, invoked as /kct/<name>"
        ),
    )
    where = install.add_mutually_exclusive_group()
    where.add_argument(
        "--target",
        dest="skills_target",
        metavar="DIR",
        default=None,
        help=(
            "Skills root to install into (default: the harness's project dir, "
            "e.g. .claude/commands; files go under DIR/kct/)"
        ),
    )
    where.add_argument(
        "--user",
        dest="skills_user",
        action="store_true",
        help=(
            "Install into the user-level skills dir (e.g. ~/.claude/commands; "
            "opencode: ~/.config/opencode/commands, honouring "
            "$OPENCODE_CONFIG_DIR / $XDG_CONFIG_HOME)"
        ),
    )
    mode = install.add_mutually_exclusive_group()
    mode.add_argument(
        "--list",
        dest="skills_list",
        action="store_true",
        help="List the packaged skills and their install state; write nothing",
    )
    mode.add_argument(
        "--check",
        dest="skills_check",
        action="store_true",
        help=(
            "Report drift between installed and packaged skills; exit 1 on "
            "missing, changed or stale files; write nothing"
        ),
    )
    install.add_argument(
        "--dry-run",
        dest="skills_dry_run",
        action="store_true",
        help="Show what would be written without writing",
    )
    install.add_argument(
        "--prune",
        dest="skills_prune",
        action="store_true",
        help="Also delete stale kct skill files the package no longer ships",
    )
    add_format_flag(install, dest="skills_format")

    locate = skills_subparsers.add_parser(
        "locate",
        help="Print where the installed kct skill files are (project, else user)",
        description=(
            "Print the installed kct skill files an agent in this directory "
            "should read. The project's own set (e.g. .claude/commands/kct/) is "
            "used whenever it holds any kct skill file, even a filtered one; "
            "only a project with none falls back to the user-level install "
            "(`kct skills install --user`). With NAME, print that one skill's "
            "file. Exit 1 when nothing is installed or the chosen set lacks "
            "NAME. Writes nothing."
        ),
    )
    locate.add_argument(
        "skills_name",
        nargs="?",
        metavar="NAME",
        default=None,
        help=(
            "Skill to locate (e.g. tapeout), or README for the namespace "
            "README; omit to list every installed skill file"
        ),
    )
    locate.add_argument(
        "--harness",
        dest="skills_harness",
        choices=list(LAYOUTS),
        default=DEFAULT_HARNESS,
        help="Agent harness whose install to look for (default: %(default)s)",
    )
    add_format_flag(
        locate,
        dest="skills_format",
        help_text=(
            "Output format (default: %(default)s). json emits "
            '{"harness", "scope", "root", "searched", "files": [{"name", "path"}], '
            '"readme"}, plus "name" and "path" with NAME'
        ),
    )
