"""Packaged ``kct`` agent skills and their per-harness installer (issue #5950).

The skill sources live here as package data, in ``kct/*.md``, so a plain
``pip install kicad-tools`` carries them. This directory is the single source of
truth. The repo's own ``.claude/commands/kct/`` is an ordinary Claude Code
install of it (issue #11787): regenerate it with ``kct skills install --harness
claude-code --prune`` at the repo root after editing a source, and
``tests/test_agent_skills_package.py`` fails when ``--check`` reports drift.

The sources use the harness-neutral placeholders of
:mod:`kicad_tools.agent_surfaces` (issue #5954). Installing renders them for
one harness and writes them in that harness's layout:

==============  ==========================  ======================================
Harness         Default target              Files written under the target
==============  ==========================  ======================================
``claude-code`` ``.claude/commands``        ``kct/<name>.md``, ``kct/README.md``
``codex``       ``.agents/skills``          ``kct-<name>/SKILL.md``,
                                            ``kct-help/README.md``
``opencode``    ``.opencode/commands``      ``kct/<name>.md``, ``kct/README.md``
==============  ==========================  ======================================

opencode (#5951) gets *commands*, not opencode skills: ``kct/<name>.md`` under
``.opencode/commands`` is the user-invoked ``/kct/<name>`` command, which takes
``$ARGUMENTS`` like a Claude Code slash command does. ``--user`` writes to
opencode's global ``commands/`` dir (``$OPENCODE_CONFIG_DIR``, else
``$XDG_CONFIG_HOME/opencode``, else ``~/.config/opencode``).
``docs/agent-surfaces.md`` records the evidence for that choice.

A new harness is one more :class:`HarnessLayout` in :data:`LAYOUTS` plus its
entry in :func:`kicad_tools.agent_surfaces.render`.
``kct skills install --harness`` takes its choices from :data:`LAYOUTS`.

The rendered skill text names *project* paths (``.claude/commands/kct/...``),
which do not exist in a project served only by a ``--user`` install.
:func:`locate_skills` (``kct skills locate``, issue #11790) is how a skill finds
its sibling files there: the project's own set when it has one, else the
user-level install -- one root for the listing and for every file read.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from kicad_tools.agent_surfaces import render

__all__ = [
    "DEFAULT_HARNESS",
    "LAYOUTS",
    "NAMESPACE",
    "NAMESPACE_README",
    "README_NAME",
    "CheckReport",
    "HarnessLayout",
    "InstallReport",
    "SkillSource",
    "SkillsLocation",
    "check_installed",
    "install_skills",
    "locate_skills",
    "packaged_skill_sources",
    "planned_files",
    "resolve_target",
    "skill_relpath",
]

#: The skill namespace. Claude Code invokes these as ``/kct:<name>``.
NAMESPACE = "kct"

#: The namespace README ships alongside the skills but is not itself a skill.
NAMESPACE_README = "README.md"

#: The harness ``kct skills install`` targets when ``--harness`` is omitted.
DEFAULT_HARNESS = "claude-code"


@dataclass(frozen=True)
class SkillSource:
    """One packaged source file, before rendering."""

    filename: str
    text: str

    @property
    def is_readme(self) -> bool:
        return self.filename == NAMESPACE_README

    @property
    def name(self) -> str:
        """The skill name: the file stem (``tapeout`` for ``tapeout.md``)."""
        return self.filename.removesuffix(".md")


def packaged_skill_sources() -> list[SkillSource]:
    """Return every packaged ``kct/*.md`` source, sorted by filename."""
    root = resources.files(__name__).joinpath(NAMESPACE)
    sources = [
        SkillSource(entry.name, entry.read_text(encoding="utf-8"))
        for entry in root.iterdir()
        if entry.is_file() and entry.name.endswith(".md")
    ]
    if not sources:
        raise FileNotFoundError(f"no packaged skills found under {root}")
    return sorted(sources, key=lambda s: s.filename)


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split ``---``-fenced YAML frontmatter from *text*.

    Only single-line ``key: value`` pairs are read, which is all the skill
    frontmatter uses. A ``---`` horizontal rule later in the body is left alone.
    Returns ``({}, text)`` when there is no frontmatter.
    """
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 3)
    if end == -1:
        return {}, text
    fields: dict[str, str] = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep and key and not key.startswith((" ", "\t")):
            fields[key.strip()] = value.strip()
    return fields, text[end + len("\n---\n") :]


# --- per-harness layouts -----------------------------------------------------


def _claude_code_files(sources: list[SkillSource]) -> dict[str, str]:
    return {f"{NAMESPACE}/{s.filename}": render(s.text, "claude-code") for s in sources}


def _codex_skill_md(source: SkillSource) -> str:
    fields, body = split_frontmatter(source.text)
    name = fields.get("name") or source.name
    description = fields.get("description")
    if not description:
        raise ValueError(f"skill {source.filename} has no frontmatter 'description:'")
    # Codex's SKILL.md takes only name/description; the Claude Code dispatch keys
    # (invocation, suggestedModel) are dropped, as scripts/install-kct.sh does.
    return (
        "---\n"
        f"name: {NAMESPACE}-{name}\n"
        "description: >-\n"
        f"  {render(description, 'codex')}\n"
        "---\n"
        f"<!-- Generated by `kct skills install` from kicad_tools/agent_skills/"
        f"{NAMESPACE}/{source.filename} (kicad-tools). Edit the upstream original, "
        "not this file; re-running the installer overwrites it. -->\n"
        f"{render(body, 'codex').rstrip(chr(10))}\n"
    )


def _codex_files(sources: list[SkillSource]) -> dict[str, str]:
    files: dict[str, str] = {}
    for source in sources:
        if source.is_readme:
            # The namespace README sits beside the always-present help skill.
            files[f"{NAMESPACE}-help/README.md"] = render(source.text, "codex")
        else:
            files[f"{NAMESPACE}-{source.name}/SKILL.md"] = _codex_skill_md(source)
    return files


#: Command-template syntax opencode expands that a skill body must not contain
#: by accident: ``!`cmd` `` runs a shell command when the command is expanded
#: (outside the agent's permission flow), and ``$1``, ``$2``... are replaced by
#: positional arguments. ``$ARGUMENTS`` is fine -- every harness expands it.
OPENCODE_TEMPLATE_HAZARDS = re.compile(r"!`|\$[0-9]")


def _opencode_command_md(source: SkillSource) -> str:
    fields, body = split_frontmatter(source.text)
    description = fields.get("description")
    if not description:
        raise ValueError(f"skill {source.filename} has no frontmatter 'description:'")
    hazard = OPENCODE_TEMPLATE_HAZARDS.search(body)
    if hazard:
        raise ValueError(
            f"skill {source.filename} contains {hazard.group(0)!r}, which opencode "
            "expands inside a command template (shell block / positional argument)"
        )
    # opencode command frontmatter takes description/agent/model/subagent; the
    # command name comes from the file path, so `name` is dropped, as are the
    # Claude Code dispatch keys. `suggestedModel` is a bare tier ("sonnet"),
    # not the provider/model id opencode's `model:` needs, so mapping it would
    # pin every user to one provider -- the session model is kept instead.
    return (
        "---\n"
        "description: >-\n"
        f"  {render(description, 'opencode')}\n"
        "---\n"
        f"<!-- Generated by `kct skills install` from kicad_tools/agent_skills/"
        f"{NAMESPACE}/{source.filename} (kicad-tools). Edit the upstream original, "
        "not this file; re-running the installer overwrites it. -->\n"
        f"{render(body, 'opencode').rstrip(chr(10))}\n"
    )


def _opencode_files(sources: list[SkillSource]) -> dict[str, str]:
    files: dict[str, str] = {}
    for source in sources:
        rel = f"{NAMESPACE}/{source.filename}"
        if source.is_readme:
            # Same place as the Claude Code layout; the help command reads it.
            files[rel] = render(source.text, "opencode")
        else:
            files[rel] = _opencode_command_md(source)
    return files


@dataclass(frozen=True)
class HarnessLayout:
    """Where and how one harness expects the ``kct`` skills."""

    harness: str
    #: Project-relative install root, used when neither --target nor --user.
    project_dir: str
    #: Home-relative install root for ``--user``.
    user_dir: str
    #: Globs (relative to the target) matching files this installer owns, used
    #: to spot stale files from an older install.
    managed_globs: tuple[str, ...]
    build: Callable[[list[SkillSource]], dict[str, str]] = field(repr=False)
    #: How a user invokes skill *name* in this harness.
    invocation: Callable[[str], str] = field(repr=False)
    #: ``(ENV_VAR, subpath)`` pairs that override ``user_dir`` for ``--user``,
    #: first set (absolute) variable wins -- for harnesses whose global config
    #: dir follows an env var rather than a fixed home-relative path.
    user_dir_env: tuple[tuple[str, str], ...] = ()

    def files(self, sources: list[SkillSource] | None = None) -> dict[str, str]:
        """Rendered content keyed by target-relative POSIX path."""
        return self.build(packaged_skill_sources() if sources is None else sources)


LAYOUTS: dict[str, HarnessLayout] = {
    "claude-code": HarnessLayout(
        harness="claude-code",
        project_dir=".claude/commands",
        user_dir=".claude/commands",
        managed_globs=(f"{NAMESPACE}/*.md",),
        build=_claude_code_files,
        invocation=lambda name: render(f"{{{{skill:{name}}}}}", "claude-code"),
    ),
    "codex": HarnessLayout(
        harness="codex",
        project_dir=".agents/skills",
        user_dir=".agents/skills",
        managed_globs=(f"{NAMESPACE}-*/SKILL.md", f"{NAMESPACE}-*/README.md"),
        build=_codex_files,
        invocation=lambda name: render(f"{{{{skill:{name}}}}}", "codex"),
    ),
    "opencode": HarnessLayout(
        harness="opencode",
        project_dir=".opencode/commands",
        user_dir=".config/opencode/commands",
        managed_globs=(f"{NAMESPACE}/*.md",),
        build=_opencode_files,
        invocation=lambda name: render(f"{{{{skill:{name}}}}}", "opencode"),
        # opencode's own resolution order for its global config dir.
        user_dir_env=(
            ("OPENCODE_CONFIG_DIR", "commands"),
            ("XDG_CONFIG_HOME", "opencode/commands"),
        ),
    ),
}


def _layout(harness: str) -> HarnessLayout:
    try:
        return LAYOUTS[harness]
    except KeyError:
        raise ValueError(f"unknown harness {harness!r}; expected one of {tuple(LAYOUTS)}") from None


def planned_files(harness: str = DEFAULT_HARNESS) -> dict[str, str]:
    """Rendered files ``install_skills`` would write, keyed by relative path."""
    return _layout(harness).files()


def resolve_target(
    harness: str = DEFAULT_HARNESS,
    target: str | Path | None = None,
    *,
    user: bool = False,
    cwd: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the install root for *harness*.

    ``target`` wins; ``user`` selects the user-level root (the layout's
    ``user_dir_env`` variables from *env*, default :data:`os.environ`, then
    ``user_dir`` under *home*); otherwise the harness's project-relative root
    under *cwd*.
    """
    layout = _layout(harness)
    if target is not None and user:
        raise ValueError("--target and --user are mutually exclusive")
    if target is not None:
        return Path(target).expanduser()
    if user:
        environ = os.environ if env is None else env
        for var, subpath in layout.user_dir_env:
            value = environ.get(var, "")
            if value and Path(value).expanduser().is_absolute():
                return Path(value).expanduser() / subpath
        return (home if home is not None else Path.home()) / layout.user_dir
    return (cwd if cwd is not None else Path.cwd()) / layout.project_dir


# --- locating an installed set (issue #11790) ---------------------------------

#: A name ``kct skills locate`` accepts: a skill name, or ``README``. Anything
#: else (a path separator, ``..``) cannot name a file inside the namespace.
_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: ``locate`` spells the namespace README this way, in every harness.
README_NAME = NAMESPACE_README.removesuffix(".md")


def _root_relative(layout: HarnessLayout, placeholder: str) -> str:
    """The path *placeholder* renders to, relative to the install root.

    The rendered skill text names project paths (``.claude/commands/kct/x.md``);
    stripping the layout's ``project_dir`` gives the same file under any root,
    so the resolver and the text an agent reads cannot disagree.
    """
    rendered = render(placeholder, layout.harness)
    prefix = f"{layout.project_dir}/"
    if not rendered.startswith(prefix):
        raise ValueError(
            f"{placeholder} renders to {rendered!r} for {layout.harness}, "
            f"outside its project dir {layout.project_dir!r}"
        )
    return rendered[len(prefix) :]


def skill_relpath(harness: str, name: str) -> str:
    """Root-relative POSIX path of skill *name*'s file (``README``: the namespace README).

    Raises:
        ValueError: if *harness* is unknown or *name* is not a plain skill name.
    """
    layout = _layout(harness)
    if not _SKILL_NAME_RE.fullmatch(name):
        raise ValueError(f"not a kct skill name: {name!r}")
    if name == README_NAME:
        return _root_relative(layout, "{{skills-readme}}")
    return _root_relative(layout, f"{{{{skill-file:{name}}}}}")


@dataclass(frozen=True)
class SkillsLocation:
    """The one install root an agent reads ``kct`` skill files from.

    ``scope`` is ``"project"`` or ``"user"``, or ``None`` (with ``root`` ``None``
    and no ``files``) when neither root holds a ``kct`` skill file.
    """

    harness: str
    scope: str | None
    root: Path | None
    #: The files matching the rendered ``{{skill-file:*}}`` glob under ``root``
    #: -- what the help skill's ``ls`` lists -- as ``(name, path)``, by path.
    files: tuple[tuple[str, Path], ...]
    #: ``(scope, root)`` for every root in precedence order, used or not.
    searched: tuple[tuple[str, Path], ...]

    def path_for(self, name: str) -> Path | None:
        """Skill *name*'s file under ``root``, or ``None`` when it is not there.

        Only ``root`` is consulted: a skill missing from a filtered project
        install is not looked up in the user-level one.

        Raises:
            ValueError: if *name* is not a plain skill name.
        """
        rel = skill_relpath(self.harness, name)  # rejects a non-name even with no root
        if self.root is None:
            return None
        path = self.root / rel
        return path if path.is_file() else None

    def to_dict(self) -> dict[str, object]:
        readme = self.path_for(README_NAME)
        return {
            "harness": self.harness,
            "scope": self.scope,
            "root": None if self.root is None else str(self.root),
            "searched": [{"scope": scope, "root": str(root)} for scope, root in self.searched],
            "files": [{"name": name, "path": str(path)} for name, path in self.files],
            "readme": None if readme is None else str(readme),
        }


def locate_skills(
    harness: str = DEFAULT_HARNESS,
    *,
    cwd: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> SkillsLocation:
    """Find the installed ``kct`` skill set an agent in *cwd* should read.

    The project root (:func:`resolve_target` under *cwd*) wins whenever it holds
    any file matching the rendered ``{{skill-file:*}}`` glob, however few: a
    filtered or older project set is used as-is. Only when it holds none is the
    user-level root (the one ``kct skills install --user`` writes) used.
    """
    layout = _layout(harness)
    pattern = _root_relative(layout, "{{skill-file:*}}")
    name_re = re.compile(re.escape(pattern).replace(re.escape("*"), "(.+)"))
    searched = (
        ("project", resolve_target(harness, cwd=cwd)),
        ("user", resolve_target(harness, user=True, home=home, env=env)),
    )
    for scope, root in searched:
        found: list[tuple[str, Path]] = []
        for path in sorted(root.glob(pattern)):
            match = name_re.fullmatch(path.relative_to(root).as_posix())
            if match and path.is_file():
                found.append((match.group(1), path))
        if found:
            return SkillsLocation(harness, scope, root, tuple(found), searched)
    return SkillsLocation(harness, None, None, (), searched)


def _stale_files(layout: HarnessLayout, target: Path, planned: dict[str, str]) -> list[str]:
    found: set[str] = set()
    for pattern in layout.managed_globs:
        for path in target.glob(pattern):
            if path.is_file():
                found.add(path.relative_to(target).as_posix())
    return sorted(found - planned.keys())


@dataclass
class InstallReport:
    harness: str
    target: Path
    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    dry_run: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "harness": self.harness,
            "target": str(self.target),
            "dry_run": self.dry_run,
            "written": self.written,
            "unchanged": self.unchanged,
            "stale": self.stale,
            "removed": self.removed,
        }


def install_skills(
    target: Path,
    harness: str = DEFAULT_HARNESS,
    *,
    dry_run: bool = False,
    prune: bool = False,
) -> InstallReport:
    """Render the packaged skills for *harness* and write them under *target*.

    Files already identical are left untouched. Managed files that the package
    no longer ships are reported as ``stale`` and only deleted with *prune*.
    Nothing outside the layout's managed paths is ever touched.
    """
    layout = _layout(harness)
    planned = layout.files()
    report = InstallReport(harness=harness, target=target, dry_run=dry_run)
    for rel, content in sorted(planned.items()):
        dst = target / rel
        if dst.is_file() and dst.read_text(encoding="utf-8") == content:
            report.unchanged.append(rel)
            continue
        report.written.append(rel)
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8")
    report.stale = _stale_files(layout, target, planned)
    if prune:
        for rel in report.stale:
            report.removed.append(rel)
            if not dry_run:
                (target / rel).unlink()
    return report


@dataclass
class CheckReport:
    harness: str
    target: Path
    ok: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    drifted: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)

    @property
    def in_sync(self) -> bool:
        return not (self.missing or self.drifted or self.stale)

    def to_dict(self) -> dict[str, object]:
        return {
            "harness": self.harness,
            "target": str(self.target),
            "in_sync": self.in_sync,
            "ok": self.ok,
            "missing": self.missing,
            "drifted": self.drifted,
            "stale": self.stale,
        }


def check_installed(target: Path, harness: str = DEFAULT_HARNESS) -> CheckReport:
    """Compare an installed skill tree against the packaged, rendered version."""
    layout = _layout(harness)
    planned = layout.files()
    report = CheckReport(harness=harness, target=target)
    for rel, content in sorted(planned.items()):
        dst = target / rel
        if not dst.is_file():
            report.missing.append(rel)
        elif dst.read_text(encoding="utf-8") != content:
            report.drifted.append(rel)
        else:
            report.ok.append(rel)
    report.stale = _stale_files(layout, target, planned)
    return report
