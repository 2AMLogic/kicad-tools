---
name: help
invocation: /kct:help
suggestedModel: sonnet
description: Explain the installed kct skills — what each does, how to invoke it, and the load-bearing conventions — by reading the files actually vendored in this repo. Introspective and strictly read-only.
---

# kct help

Orient a user inside a consumer PCB-design repo that has kicad-tools installed:
**which `/kct:*` skills are present, what each one is for, the load-bearing
conventions, and where to start.** This is a *meta-skill* — it describes the
other skills by reading the files actually vendored under
`.claude/commands/kct/`, so it never drifts from a version-skewed or
`--skills=`-filtered install. A project with no kct skills of its own is served
by the user-level install instead (see *Skills root* below).

> **The `kct` namespace.** This skill lives in `.claude/commands/kct/` — the
> kicad-tools-native, harness-agnostic agent-tool namespace, invoked as
> `/kct:help`. It runs from inside a **consumer repo** and assumes nothing
> about the current directory being the kicad-tools source checkout.

> **Strictly read-only.** This skill only *reads* `.md` files and (optionally)
> `.kct/install-metadata.json` to describe what is installed; the one `kct`
> command it runs, `kct skills locate`, only prints paths. It **never**
> invokes another `/kct:*` skill, never opens/modifies/routes/checks/exports a
> `.kicad_pcb`, and **never writes any file**. It takes no board argument
> because it never touches a board. See the Notes section.

## Model selection

The help command reads the installed skill descriptions and summarizes them in an orientation table. Codex CLI and opencode use the session’s selected model. When the installed frontmatter includes `suggestedModel: sonnet`, it suggests a model for this task. An explicit dispatch choice or role configuration takes precedence.

## Arguments

**Arguments**: `$ARGUMENTS`

`$ARGUMENTS` is `[<command>]` — an *optional* skill name (e.g. `ee-review`).
It is **not** a board path: this skill takes no board argument and touches no
board.

| Token | Meaning |
|-------|---------|
| *(none)* | **Overview mode.** Render a one-screen orientation: every installed `/kct:*` skill (one line each from its frontmatter), the load-bearing conventions, and a "start here" pointer. |
| `<command>` | **Detail mode.** Summarize exactly one installed skill (`<command>.md`): its usage/arguments, what it does, one concrete example invocation, and whether it is read-only or writes to the board. If `<command>.md` does not exist, say so and fall back to the overview's skill list. |

## Skills root — the project's set first, else the user-level install

Every skill file read below comes from **one** place, the *skills root*, chosen
once per run:

1. **The project's own set**, `.claude/commands/kct/`. If it holds any kct skill file
   it is the root, however few — a filtered or older set is described as it is.
   A skill missing from it is *not installed here*; never fill the gap from the
   user-level install.
2. **Otherwise the user-level install**, which lives outside the project
   (written by `kct skills install --harness claude-code --user`).

`kct skills locate --harness claude-code` applies exactly this rule and prints
the skill files of the root it chose. With a name it prints that one file's
path, and exits 1 when the root does not have it:
`kct skills locate --harness claude-code <command>`
(`README` in place of `<command>` is the namespace README). The
project-relative paths in this document (`.claude/commands/kct/<command>.md`,
`.claude/commands/kct/README.md`) are where those files sit in a project install; when the
root is the user-level install, read the path `kct skills locate` prints
instead.

## Overview mode (no argument) — introspect, never hardcode

Do **not** hardcode the skill list in this document. Build it at run time from
the files actually present:

1. **List the vendored skills.** Read the directory of this namespace — the
   project's set, or the user-level install when the project has none:

   ```bash
   ls .claude/commands/kct/*.md 2>/dev/null || kct skills locate --harness claude-code
   ```

   Whichever half of that command answers is the skills root: read every
   file below from that same place.

   For each skill file other than the namespace README and this help skill,
   read its YAML `description`, and its `name` when the frontmatter has one. A
   skill can be stored as `<name>.md` or as `kct-<name>/SKILL.md`. Prefer the
   frontmatter `name`; where it is absent (opencode command files omit it, the
   file path being the command name), take the name from the filename `<name>.md`.
   Render one row per installed skill with its name, purpose, and invocation,
   written as `/kct:<name>` where `<name>` is the skill name without any
   `kct-` prefix. Include a suggested model only when that optional metadata
   is present; harnesses without per-skill model dispatch ignore it. Do not
   infer the installed skill list from the namespace README's full catalog.

2. **Caption with install metadata, if present.** If
   `.kct/install-metadata.json` exists, read it and caption the overview with
   its `kct_version`, `install_date`, and `skills_selected` fields, e.g.
   *"kicad-tools v0.15.1, installed 2026-07-11, skills: ee-review,
   manufacturing-readiness, …"*.

   ```bash
   cat .kct/install-metadata.json   # optional — absent on some installs
   ```

   **Fallback (metadata absent):** a `--path` dev-mode install predating this
   file, or reading from the kicad-tools *source* checkout itself, may have no
   `.kct/install-metadata.json`. Do **not** error — just omit the version/date
   caption and list whatever `.md` files are present.

3. **Surface the load-bearing conventions.** Point the user at the vendored
   convention files rather than restating them here (they are owned by the
   installer and must not be duplicated a third time):

   - **`.kct/CONVENTIONS.md`** — the four load-bearing conventions verbatim
     (build the native router backend, cross-gate DRC with
     `kicad-cli pcb drc --refill-zones`, artifact-first, and per-rule
     manufacturing warning baselines). Read this before
     routing or manufacturing sign-off. If `.kct/CONVENTIONS.md` is absent
     (an install predating it), fall back to the guarded kicad-tools block in
     the repo's `CLAUDE.md`, which carries the same pointer.
   - **`.claude/commands/kct/README.md`** (user-level install: the path
     `kct skills locate --harness claude-code README` prints) — why the `kct`
     namespace exists and the canonical skills table.

4. **Start here.** Close with a short pointer: read `.kct/CONVENTIONS.md`
   first, then run `/kct:help <command>` for details on any single skill, or
   read `.claude/commands/kct/README.md` for the namespace overview. For the `kct` workflow,
   the `--format json` contract and the sign-off rule, run `kct agent-guide`
   (the primer shipped with kicad-tools, the same in every harness).

## Detail mode (`/kct:help <command>`)

Read the skill's file from the skills root and **summarize** it — do not
reproduce it. In a project install that is `.claude/commands/kct/<command>.md`; when the
project has no kct skills of its own, it is the path
`kct skills locate --harness claude-code <command>` prints:

- **Usage / arguments** — the `## Arguments` table (what `$ARGUMENTS` accepts).
- **What it does** — two or three sentences from the body, not a copy of it.
- **One concrete example** — a single realistic invocation, e.g.
  `/kct:<command> <its-argument>`.
- **Read-only or writes?** — state plainly whether the skill only reads, or
  writes an artifact / edits a `.kicad_pcb`.

This is a *summary*, not a reimplementation — do not execute the skill.

If the skills root has no such file (`.claude/commands/kct/<command>.md` is absent from
the project's set, or `kct skills locate` exits 1), say so plainly and list
what **is** installed (the same introspective list as overview mode) so the
user can pick a real one.

## Notes

- **Read-only, always.** This skill reads `.md` files and optionally
  `.kct/install-metadata.json`, and finds them with `ls` or the read-only
  `kct skills locate`. It never invokes another skill, never runs
  `kct check` / `kct export` / routing, never opens or modifies a
  `.kicad_pcb`, and writes nothing.
- **No board argument.** Unlike the per-board skills, `/kct:help` takes no
  board path — it describes tools, it does not operate on a board.
- **Introspective, never hardcoded.** The skill list always comes from the
  files present in the skills root (`.claude/commands/kct/` in a project install), so
  adding or removing a skill file changes the overview automatically — there is
  no second list to keep in sync.
