"""Ship a board's 3D bodies inside ``kicad_project.zip`` (Issue #7688).

A packaged board whose footprints reference ``${KICAD10_3DMODEL_DIR}/...`` is
not self-contained: a recipient sees bodies only when their KiCad has the same
library files, and nothing tells them that a referenced STEP file exists
nowhere. Embedding the bodies (``kicad-embed://``) is a documented non-goal
(``docs/research/3d-model-coverage.md``): KiCad validates an undocumented
checksum on load.

:func:`bundle_project_models` is the post-processing step both packagers run
on the *packaged copy* of the board --
``export.manufacturing._create_project_zip`` and
``readiness_cmd._normalize_project_archive``. Every ``(model ...)`` ref that
resolves on the exporting host to a redistributable file is copied into a
``3dmodels/`` folder beside the ``.kicad_pcb`` and rewritten to
``${KIPRJMOD}/3dmodels/<name>``. The checked board is never modified.

Source tiers (:func:`kicad_tools.pcb.model_audit.model_source`):

``kicad``    a stock KiCad library body. CC-BY-SA 4.0 with the KiCad Libraries
             exception: redistributable when the copies keep their attribution
             and license document, which ``3dmodels/ATTRIBUTION.md`` carries.
``project``  a body of the exporting project. Its own license notice, when its
             directory holds one, travels beside it.
``other``    a file reached by any other route (an absolute path, another
             environment variable). The publisher owns its license; the
             manifest lists it as ``other``.
``lcsc``     an EasyEDA/LCSC body: never bundled, because nothing grants
             redistribution (research note section 3, #7686). Reported as
             excluded. Recognised by its ref text, its location, a sibling
             ``.meta.json`` that records ``source=lcsc`` and a content match
             against the LCSC cache -- the checks of
             :mod:`kicad_tools.pcb.lcsc_guard` -- and applied to the final
             member set of both packagers (:func:`drop_excluded_bodies`,
             :func:`excluded_archive_members`), not only to the refs, so a body
             a library folder or a dependency inventory carries is dropped too.

Only a supported 3D body file (``MODEL_SUFFIXES``: STEP and VRML) is ever
copied, whatever tier its ref resolves in.

A ref that resolves to no file stays as written and is reported as
``dangling``. Embedded refs are left alone.

Provenance stays environment-free: :func:`restore_bundled_model_refs` maps a
packaged board back onto its checked bytes without touching a model library,
so readiness and ``kct check`` verify a bundle on a host that has none.

An export may pin the other package contents: ``kct export
--no-project-models`` bundles nothing, whatever the host resolves
(:func:`unbundled_project_models`, Issue #11919). A recipe that delivers its
checked board verbatim, and whose archives are rebuilt from files beside the
board, keeps the same package on every host that way.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

__all__ = [
    "ATTRIBUTION_MEMBER",
    "BUNDLED_PREFIX",
    "BUNDLED_SOURCES",
    "MODELS_DIR",
    "ModelBundle",
    "ModelRef",
    "RestoredBoard",
    "bundle_project_models",
    "drop_excluded_bodies",
    "excluded_archive_members",
    "excluded_body_reason",
    "is_model_notice",
    "model_variables",
    "packed_model_bytes",
    "packaged_board_matches",
    "place_models",
    "restore_bundled_model_refs",
    "unbundled_project_models",
]

logger = logging.getLogger(__name__)

#: Archive folder, beside the delivered ``.kicad_pcb``, that holds the bodies.
MODELS_DIR = "3dmodels"
#: The ref every bundled body is rewritten to.
BUNDLED_PREFIX = "${KIPRJMOD}/" + MODELS_DIR + "/"
#: License and attribution notice written beside bundled KiCad library bodies.
ATTRIBUTION_MEMBER = MODELS_DIR + "/ATTRIBUTION.md"
#: Source tiers that may be copied into a package.
BUNDLED_SOURCES = ("kicad", "project", "other")

_VARIABLE = re.compile(r"\$\{([^}]+)\}|\$\(([^)]+)\)")
_KICAD_MODEL_VAR = re.compile(r"KICAD\d+_3DMODEL_DIR")
#: A project body's own license notice: ``LICENSE.md``, ``ATTRIBUTION.txt``,
#: ``COPYING``, ... in the directory the body was copied from.
_NOTICE_NAME = re.compile(r"^(licen[cs]e|copying|attribution|credits|notice)", re.IGNORECASE)
_NOTICE_SUFFIXES = (".md", ".txt", "")

_LCSC_REASON = (
    "EasyEDA/LCSC bodies are never redistributed: nothing grants a right to "
    "ship them (research note section 3, #7686)"
)
#: Why an export that bundles nothing left a ref as written (``kct export
#: --no-project-models``, Issue #11919).
NOT_BUNDLED_REASON = "not bundled: this export ships no 3D bodies (kct export --no-project-models)"
#: Audit classes whose ``path`` is a file that exists.
_READABLE_CLASSES = ("resolved", "placeholder", "lcsc_content_changed")


@dataclass
class ModelRef:
    """One ``(model ...)`` ref of the checked board, and what packaging did with it."""

    reference: str
    """Footprint reference designator, ``""`` when the block has none."""
    raw: str
    """The ref exactly as the board spells it."""
    node: int = -1
    """Ordinal of the ref's ``(model ...)`` node among the board's model nodes."""
    quoted: bool = True
    """Whether the checked board writes the ref as a quoted string."""
    member: str | None = None
    """The ``3dmodels/`` member the packaged ref points at, when it was bundled."""
    report: str = ""
    """``dangling`` or ``excluded`` when the ref was left as written."""
    reason: str = ""


@dataclass
class ModelBundle:
    """The bodies one board's package carries, and the ref rewrites that point at them."""

    refs: list[ModelRef] = field(default_factory=list)
    #: Archive members relative to the board's directory (``3dmodels/...``).
    members: dict[str, bytes] = field(default_factory=dict)
    #: Source tier of each body member; a notice member has no entry. A body
    #: that several refs supplied from different tiers reports ``kicad`` first
    #: (its attribution is owed), then ``project``, then ``other``, whichever
    #: ref came first.
    origins: dict[str, str] = field(default_factory=dict)
    #: Every tier that supplied each body member.
    tiers: dict[str, set[str]] = field(default_factory=dict)
    #: Checked ref text -> packaged ref text, for every bundled ref.
    rewrites: dict[str, str] = field(default_factory=dict)
    pcb: bytes = b""
    #: Compressed size the members add to the archive, once it is written.
    growth_bytes: int | None = None

    @property
    def size_bytes(self) -> int:
        """Uncompressed size of the members."""
        return sum(len(data) for data in self.members.values())

    def rewrite(self, data: bytes) -> bytes:
        """Apply this bundle's ref rewrites to *data*.

        Idempotent: a ref that already points at a member of this bundle is
        left alone, so an archive the exporter bundled is not bundled twice.
        """
        if not self.rewrites:
            return data
        text = _decode(data)
        edits: list[tuple[int, int, str]] = []
        for node in _model_nodes(text):
            token = _ref_token(node.text)
            if token is None:
                continue
            raw, a, b = token
            if raw.startswith(BUNDLED_PREFIX) and raw[len(BUNDLED_PREFIX) :] in self.members:
                continue
            replacement = self.rewrites.get(raw)
            if replacement is not None:
                edits.append((node.start + a, node.start + b, f'"{replacement}"'))
        return _encode(_apply(text, edits))

    def to_dict(self) -> dict[str, Any]:
        """The manifest's ``models`` section."""
        bodies = sorted(self.origins)
        bundled: dict[str, dict[str, Any]] = {
            member: {
                "member": member,
                "source": self.origins[member],
                "sources": sorted(self.tiers.get(member, {self.origins[member]})),
                "origins": [],
                "sha256": hashlib.sha256(self.members[member]).hexdigest(),
                "size": len(self.members[member]),
                "refs": [],
            }
            for member in bodies
        }
        left: dict[tuple[str, str], dict[str, Any]] = {}
        embedded = 0
        for ref in self.refs:
            if ref.member is not None:
                entry = bundled[ref.member]
                if ref.raw not in entry["origins"]:
                    entry["origins"].append(ref.raw)
            elif ref.report:
                entry = left.setdefault(
                    (ref.report, ref.raw), {"path": ref.raw, "refs": [], "reason": ref.reason}
                )
            else:
                embedded += 1
                continue
            if ref.reference and ref.reference not in entry["refs"]:
                entry["refs"].append(ref.reference)
        for entry in bundled.values():
            entry["origins"].sort()
            entry["refs"].sort()
        counts = {
            "bundled": len(bundled),
            "dangling": sum(1 for kind, _ in left if kind == "dangling"),
            "excluded": sum(1 for kind, _ in left if kind == "excluded"),
            "embedded": embedded,
        }
        report: dict[str, Any] = {"dir": MODELS_DIR, "counts": counts}
        if bundled:
            report["bundled"] = list(bundled.values())
        for kind in ("dangling", "excluded"):
            if counts[kind]:
                report[kind] = [entry for (reported, _), entry in left.items() if reported == kind]
        notices = sorted(set(self.members) - set(self.origins))
        if notices:
            report["notices"] = notices
        bindings = [
            {
                "node": ref.node,
                "reference": ref.reference,
                "ref": ref.raw,
                "quoted": ref.quoted,
                "member": ref.member,
            }
            for ref in self.refs
            if ref.member is not None
        ]
        if bindings:
            # The checked board's own refs, node by node: what a verifier maps
            # the packaged board back through, so an edit to the checked board
            # after packaging is not erased by restoring from the edited board.
            report["bindings"] = bindings
        report["size_bytes"] = self.size_bytes
        if self.growth_bytes is not None:
            report["growth_bytes"] = self.growth_bytes
        return report


@dataclass(frozen=True)
class RestoredBoard:
    """A packaged board mapped back onto its checked refs."""

    data: bytes
    #: ``3dmodels/`` names the packaging rewrote refs to.
    rewritten: frozenset[str]
    #: Every ``3dmodels/`` name the packaged board references.
    referenced: frozenset[str]


@dataclass(frozen=True)
class _Node:
    text: str
    start: int
    reference: str


def model_variables(pcb_path: Path) -> dict[str, str]:
    """Variables that resolve model refs for *pcb_path* on this host.

    The render environment (:func:`kicad_tools.pcb.model_audit.build_environment`),
    plus the synced pinned model subset (#7683) for every supported
    ``KICADn_3DMODEL_DIR`` the host leaves unset or points at a missing
    directory: the pinned toolchain renders from that subset, so it is also
    where a bundle takes the bodies a pinned render shows.
    """
    from kicad_tools.cli import runner
    from kicad_tools.pcb import model_audit

    variables = dict(model_audit.build_environment("host", pcb_path=pcb_path))
    pinned = model_audit.resolve_pinned_model_dir()
    if pinned is not None:
        # A host with no model library configured defines none of these, so the
        # supported names are filled in, not only the ones already in the
        # environment (a synced cache would otherwise be ignored).
        names = {*runner.KICAD_3DMODEL_ENV_VARS, *variables}
        for name in sorted(names):
            if not _KICAD_MODEL_VAR.fullmatch(name):
                continue
            value = variables.get(name)
            if value is None or not Path(value).is_dir():
                variables[name] = str(pinned)
    return variables


def bundle_project_models(
    data: bytes,
    *,
    pcb_path: Path,
    boundary: Path | None = None,
    variables: Mapping[str, str] | None = None,
) -> ModelBundle:
    """Plan the ``3dmodels/`` members of the board in *data*.

    *pcb_path* is the checked board's location: ``KIPRJMOD`` and the root of
    relative refs. *boundary* is the project a ``project`` body must stay
    inside (the PCB directory by default); a project-relative ref that reaches
    through a symlink to a file outside it is excluded, like any other library
    member that leaves the project (#8763). *variables* overrides the host's
    resolution environment.
    """
    from kicad_tools.pcb import model_audit

    bundle = ModelBundle(pcb=data)
    text = _decode(data)
    nodes = _model_nodes(text)
    if not nodes:
        return bundle
    pcb_dir = pcb_path.resolve().parent
    boundary = (boundary if boundary is not None else pcb_dir).resolve()
    if variables is None:
        variables = model_variables(pcb_path)

    from kicad_tools.pcb.lcsc_guard import MODEL_SUFFIXES, lcsc_cache_digests

    digests = lcsc_cache_digests()
    roots = _library_roots(variables)
    edits: list[tuple[int, int, int]] = []  # (token start, token end, ref index)
    copies: dict[int, tuple[str, str, Path]] = {}  # ref index -> (member, tier, file)
    contents: dict[int, bytes] = {}
    for ordinal, node in enumerate(nodes):
        token = _ref_token(node.text)
        if token is None:
            continue
        raw, a, b = token
        ref = ModelRef(reference=node.reference, raw=raw, node=ordinal, quoted=b - a != len(raw))
        bundle.refs.append(ref)
        index = len(bundle.refs) - 1
        edits.append((node.start + a, node.start + b, index))
        if not raw:
            ref.report, ref.reason = "dangling", "empty model path"
            continue
        if raw.startswith("kicad-embed://"):
            continue
        klass, path, reason = model_audit.classify_ref(raw, variables, pcb_dir, set())
        tier = model_audit.model_source(raw, path, pcb_dir, digests, roots)
        if klass not in _READABLE_CLASSES:
            excluded = tier == "lcsc"
            ref.report = "excluded" if excluded else "dangling"
            ref.reason = _LCSC_REASON if excluded else reason
        elif tier == "lcsc":
            ref.report, ref.reason = "excluded", _LCSC_REASON
        elif tier in BUNDLED_SOURCES and path is not None:
            body = Path(path)
            if body.suffix.lower() not in MODEL_SUFFIXES:
                ref.report = "excluded"
                ref.reason = f"not a supported 3D model file ({body.suffix or 'no suffix'})"
            elif tier == "project" and not body.resolve().is_relative_to(boundary):
                ref.report = "excluded"
                ref.reason = "resolves outside the project through a symlink"
            elif tier == "kicad" and not _inside_any(body, roots):
                ref.report = "excluded"
                ref.reason = "resolves outside the KiCad 3D model library"
            else:
                try:
                    contents[index] = body.read_bytes()
                except OSError as exc:
                    detail = exc.strerror or str(exc)
                    ref.report, ref.reason = "dangling", f"model file could not be read: {detail}"
                else:
                    copies[index] = (
                        _proposed_member(raw, tier, body, pcb_dir, boundary, roots),
                        tier,
                        body,
                    )
        else:  # pragma: no cover - model_source returns a bundled tier or lcsc
            ref.report, ref.reason = "excluded", f"unknown source tier {tier!r}"

    members = _assign_members(copies, contents)
    for index, member in sorted(members.items()):
        ref = bundle.refs[index]
        bundle.members.setdefault(member, contents[index])
        tier = copies[index][1]
        bundle.tiers.setdefault(member, set()).add(tier)
        ref.member = member
        bundle.rewrites[ref.raw] = BUNDLED_PREFIX + member.removeprefix(MODELS_DIR + "/")
    bundle.pcb = _encode(
        _apply(
            text,
            [
                (a, b, f'"{bundle.rewrites[bundle.refs[index].raw]}"')
                for a, b, index in edits
                if bundle.refs[index].member is not None
            ],
        )
    )
    for member, tiers in bundle.tiers.items():
        # Attribution follows the bytes: a body some ref took from the KiCad
        # library carries it, however many project refs name the same bytes.
        bundle.origins[member] = next(t for t in BUNDLED_SOURCES if t in tiers)
    if "kicad" in bundle.origins.values():
        _add_attribution(bundle)
    _add_project_notices(bundle, copies, members)
    return bundle


def unbundled_project_models(data: bytes) -> ModelBundle:
    """The plan of an export that bundles nothing (Issue #11919).

    Every ``(model ...)`` ref of the board in *data* is left exactly as written
    and reported as ``excluded`` with :data:`NOT_BUNDLED_REASON`. Nothing is
    resolved, so the package is the same on a host that holds every stock body
    as on one that holds none. ``pcb`` is *data* and there are no members.
    """
    bundle = ModelBundle(pcb=data)
    for ordinal, node in enumerate(_model_nodes(_decode(data))):
        token = _ref_token(node.text)
        if token is None:
            continue
        raw, a, b = token
        if raw.startswith("kicad-embed://"):
            bundle.refs.append(
                ModelRef(reference=node.reference, raw=raw, node=ordinal, quoted=b - a != len(raw))
            )
            continue
        bundle.refs.append(
            ModelRef(
                reference=node.reference,
                raw=raw,
                node=ordinal,
                quoted=b - a != len(raw),
                report="excluded",
                reason=NOT_BUNDLED_REASON,
            )
        )
    return bundle


def restore_bundled_model_refs(
    packaged: bytes, bindings: Iterable[Mapping[str, Any]] | None
) -> RestoredBoard:
    """Map a packaged board back onto the refs the export recorded.

    *bindings* is the manifest's ``models.bindings``: for each ref the packaging
    rewrote, the node it sits in, its original spelling and the member it now
    names. The original refs come from that record, never from the board being
    checked: a checked board edited after packaging must not be able to supply
    the refs that make the comparison pass. A packaged board with no bindings,
    or one the bindings do not describe (a node out of range, a ref that does
    not name the recorded member), is not this transform's output and comes
    back unchanged with nothing rewritten.
    """
    text = _decode(packaged)
    nodes = _model_nodes(text)
    referenced: set[str] = set()
    for node in nodes:
        token = _ref_token(node.text)
        if token is not None and token[0].startswith(BUNDLED_PREFIX):
            referenced.add(token[0].removeprefix(BUNDLED_PREFIX))
    unchanged = RestoredBoard(packaged, frozenset(), frozenset(referenced))
    edits: list[tuple[int, int, str]] = []
    rewritten: set[str] = set()
    seen: set[int] = set()
    for binding in bindings or ():
        try:
            index, original = int(binding["node"]), str(binding["ref"])
            member, quoted = str(binding["member"]), bool(binding["quoted"])
        except (KeyError, TypeError, ValueError):
            return unchanged
        if not 0 <= index < len(nodes) or index in seen:
            return unchanged
        seen.add(index)
        token = _ref_token(nodes[index].text)
        if token is None or token[0] != BUNDLED_PREFIX + member.removeprefix(MODELS_DIR + "/"):
            return unchanged
        raw, a, b = token
        spelled = f'"{original}"' if quoted else original
        edits.append((nodes[index].start + a, nodes[index].start + b, spelled))
        rewritten.add(raw.removeprefix(BUNDLED_PREFIX))
    if not edits:
        return unchanged
    edits.sort()
    return RestoredBoard(_encode(_apply(text, edits)), frozenset(rewritten), frozenset(referenced))


def packaged_board_matches(
    archived: bytes, source: bytes, bindings: Iterable[Mapping[str, Any]] | None
) -> bool:
    """Whether *archived* is the checked board *source*, with its model refs bundled or not.

    The restoration uses the export's recorded *bindings*, so it needs no model
    library and cannot be satisfied by editing the checked board.
    """
    return archived == source or restore_bundled_model_refs(archived, bindings).data == source


def place_models(members: Mapping[str, bytes], board_member: str) -> dict[str, bytes]:
    """Key a bundle's members by archive name, beside the delivered board."""
    directory = PurePosixPath(board_member).parent
    return {(directory / name).as_posix(): data for name, data in members.items()}


def packed_model_bytes(archive: Path, board_member: str) -> int | None:
    """Compressed size the ``3dmodels/`` members of *archive* add, when it carries any."""
    prefix = (PurePosixPath(board_member).parent / MODELS_DIR).as_posix() + "/"
    try:
        with zipfile.ZipFile(archive) as zf:
            packed = [
                info.compress_size for info in zf.infolist() if info.filename.startswith(prefix)
            ]
    except (OSError, zipfile.BadZipFile):
        return None
    return sum(packed) if packed else None


def is_model_notice(member: str) -> bool:
    """Whether an archive member under ``3dmodels/`` is a license or attribution notice."""
    name = PurePosixPath(member)
    return _is_notice_name(name.name) and name.suffix.lower() in _NOTICE_SUFFIXES


def _library_roots(variables: Mapping[str, str]) -> list[Path]:
    """Directories a ``kicad`` body must lie in: the model library variables and the pinned subset."""
    from kicad_tools.pcb import model_audit

    roots = [
        Path(value).resolve()
        for name, value in variables.items()
        if _KICAD_MODEL_VAR.fullmatch(name) and Path(value).is_dir()
    ]
    pinned = model_audit.resolve_pinned_model_dir()
    if pinned is not None:
        roots.append(Path(pinned).resolve())
    return roots


def _inside_any(path: Path, roots: Iterable[Path]) -> bool:
    resolved = path.resolve()
    return any(resolved.is_relative_to(root) for root in roots)


def excluded_body_reason(path: Path, digests: Mapping[str, str] | None = None) -> str | None:
    """Why the file at *path* may not ship in a package, or ``None``.

    Only a 3D body file (``MODEL_SUFFIXES``) can be excluded, and only as an
    EasyEDA/LCSC body (:func:`kicad_tools.pcb.model_audit.model_source`: its
    name, location, sibling ``.meta.json`` record or a content match against
    the LCSC cache).
    """
    from kicad_tools.pcb import model_audit
    from kicad_tools.pcb.lcsc_guard import MODEL_SUFFIXES

    if path.suffix.lower() not in MODEL_SUFFIXES or not path.is_file():
        return None
    return (
        _LCSC_REASON if model_audit.model_source(path.name, path, None, digests) == "lcsc" else None
    )


def drop_excluded_bodies(paths: Iterable[Path]) -> list[Path]:
    """*paths* without the EasyEDA/LCSC bodies that must never be packaged.

    Applied to every file inventory a packager writes (library folders,
    dependency inventories, symlinked members), because a ref scan alone does
    not see a body that a folder carries: the final member set is what ships.
    """
    from kicad_tools.pcb.lcsc_guard import lcsc_cache_digests

    digests = lcsc_cache_digests()
    kept: list[Path] = []
    for path in paths:
        reason = excluded_body_reason(path, digests)
        if reason is None:
            kept.append(path)
        else:
            logger.warning("Not packaging %s: %s", path, reason)
    return kept


def excluded_archive_members(members: Mapping[str, bytes]) -> dict[str, str]:
    """Archive members (name -> bytes) that are LCSC bodies, with the reason.

    Decided from what the archive itself holds, so it applies to an archive on
    any host: a name that is an LCSC id, a folder named for LCSC/EasyEDA, a
    ``.meta.json`` beside the body that records ``source=lcsc``, or bytes equal
    to a body of the LCSC cache.
    """
    from kicad_tools.pcb.lcsc_guard import MODEL_SUFFIXES, lcsc_cache_digests
    from kicad_tools.pcb.lcsc_models import CACHE_SOURCE
    from kicad_tools.pcb.model_audit import _LCSC_DIR, _LCSC_FILE

    digests: Mapping[str, str] | None = None
    found: dict[str, str] = {}
    for name, data in members.items():
        pure = PurePosixPath(name)
        if pure.suffix.lower() not in MODEL_SUFFIXES:
            continue
        reason = None
        if _LCSC_FILE.match(pure.name) or _LCSC_DIR.search(pure.parent.as_posix()):
            reason = _LCSC_REASON
        else:
            for sibling in (
                pure.with_name(pure.name + ".meta.json"),
                pure.with_suffix(".meta.json"),
            ):
                recorded = members.get(sibling.as_posix())
                if recorded is None:
                    continue
                try:
                    meta = json.loads(recorded)
                except ValueError:
                    continue
                if isinstance(meta, dict) and meta.get("source") == CACHE_SOURCE:
                    reason = _LCSC_REASON
                    break
        if reason is None:
            digests = lcsc_cache_digests() if digests is None else digests
            if hashlib.sha256(data).hexdigest() in digests:
                reason = _LCSC_REASON
        if reason is not None:
            found[name] = reason
    return found


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="surrogateescape")


def _encode(text: str) -> bytes:
    return text.encode("utf-8", errors="surrogateescape")


def _apply(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Replace each ``(start, end, replacement)`` span of *text*, last span first."""
    for a, b, replacement in reversed(edits):
        text = text[:a] + replacement + text[b:]
    return text


def _token_text(raw: str, a: int, b: int) -> str:
    """The ref *token* as its file spelled it: quoted when its span covered the quotes."""
    return raw if b - a == len(raw) else f'"{raw}"'


def _model_nodes(text: str) -> list[_Node]:
    """Every ``(model ...)`` node in *text*, in file order, with its footprint's reference."""
    from kicad_tools.pcb.models3d import _REFERENCE_RE, _model_node_spans, iter_footprint_blocks

    nodes: list[_Node] = []
    # Footprint boundaries come from the s-expression, not the line layout:
    # KiCad loads a board whose line breaks were collapsed all the same.
    for block in iter_footprint_blocks(text, line_start_only=False):
        body = text[block.start : block.end + 1]
        match = _REFERENCE_RE.search(body)
        reference = match.group(1) if match else ""
        nodes.extend(
            _Node(body[a:b], block.start + a, reference) for a, b in _model_node_spans(body)
        )
    return nodes


def _ref_token(node: str) -> tuple[str, int, int] | None:
    from kicad_tools.pcb.models3d import model_ref_token

    return model_ref_token(node)


def _relative(name: str) -> str | None:
    """*name* as a plain relative POSIX path, or ``None`` when it cannot be an archive name."""
    pure = PurePosixPath(name)
    if not pure.name or pure.is_absolute() or ".." in pure.parts or "\\" in name or ":" in name:
        return None
    return pure.as_posix()


def _proposed_member(
    raw: str, tier: str, path: Path, pcb_dir: Path, boundary: Path, roots: Iterable[Path] = ()
) -> str:
    """The stable name of a body: its path under the root its ref names.

    A KiCad library body keeps its library-relative path
    (``Resistor_SMD.3dshapes/R_0805_2012Metric.step``), so bodies of different
    libraries never share a name. A project body keeps its path under the
    project. Anything else is filed under its file name.
    """
    if tier == "kicad":
        for match in _VARIABLE.finditer(raw):
            if _KICAD_MODEL_VAR.fullmatch(match.group(1) or match.group(2)):
                relative = _relative(raw[match.end() :].lstrip("/"))
                if relative:
                    return f"{MODELS_DIR}/{relative}"
    if tier == "kicad":
        resolved = path.resolve()
        for library in roots:
            if resolved.is_relative_to(library):
                relative = _relative(resolved.relative_to(library).as_posix())
                if relative:
                    return f"{MODELS_DIR}/{relative}"
    if tier == "project":
        resolved = path.resolve()
        for root in (pcb_dir, boundary):
            if resolved.is_relative_to(root):
                relative = _relative(resolved.relative_to(root).as_posix())
                if relative is None:
                    break
                if relative == MODELS_DIR or relative.startswith(MODELS_DIR + "/"):
                    return relative
                return f"{MODELS_DIR}/{relative}"
    return f"{MODELS_DIR}/{path.name}"


def _assign_members(
    copies: dict[int, tuple[str, str, Path]], contents: dict[int, bytes]
) -> dict[int, str]:
    """Member name of each copied file; identical content ships once.

    A name is the lexicographically first one proposed for that content,
    whichever ref proposed it, so the result does not depend on file order.
    Two different bodies that would share a name each keep their own.
    """
    by_content: dict[str, set[str]] = {}
    claimed: dict[str, set[str]] = {}
    digests = {index: hashlib.sha256(data).hexdigest() for index, data in contents.items()}
    for index, (proposed, _, _) in copies.items():
        by_content.setdefault(digests[index], set()).add(proposed)
        claimed.setdefault(proposed.casefold(), set()).add(digests[index])
    member_of_content: dict[str, str] = {}
    for digest, names in by_content.items():
        chosen = next((n for n in sorted(names) if len(claimed[n.casefold()]) == 1), None)
        if chosen is None:
            pure = PurePosixPath(min(names))
            chosen = pure.with_name(f"{pure.stem}-{digest[:8]}{pure.suffix}").as_posix()
        member_of_content[digest] = chosen
    return {index: member_of_content[digests[index]] for index in copies}


def _unique(members: dict[str, bytes], name: str, data: bytes) -> str:
    """*name*, or a content-suffixed one when a different file already holds it."""
    if name in members and members[name] != data:
        digest = hashlib.sha256(data).hexdigest()[:8]
        pure = PurePosixPath(name)
        name = pure.with_name(f"{pure.stem}-{digest}{pure.suffix}").as_posix()
    members[name] = data
    return name


def _add_attribution(bundle: ModelBundle) -> None:
    """Write the notice CC-BY-SA 4.0 requires beside the bundled KiCad library bodies."""
    from kicad_tools.pcb.models3d_pinned import DATA_DIR

    library = sorted(m for m in bundle.members if bundle.origins.get(m) == "kicad")
    rows = "\n".join(
        f"| `{MODELS_DIR}/{member.removeprefix(MODELS_DIR + '/')}` |"
        f" `{hashlib.sha256(bundle.members[member]).hexdigest()}` |"
        for member in library
    )
    try:
        license_text = (DATA_DIR / "KICAD_LIBRARIES_LICENSE.md").read_text(encoding="utf-8")
    except OSError:  # pragma: no cover - a broken install
        license_text = "See https://www.kicad.org/libraries/license/."
    lines = [
        "# Attribution: bundled 3D models",
        "",
        f"`{MODELS_DIR}/` holds the 3D bodies the packaged board's footprints reference, so",
        "the project opens with its bodies on a KiCad installation that has no 3D model",
        "library. Bundled by kicad-tools (issue #7688); the checked project was not modified.",
        "",
        "## KiCad library models",
        "",
        "These files are unmodified copies from the stock KiCad 3D model library",
        "([kicad-packages3D](https://gitlab.com/kicad/libraries/kicad-packages3D)).",
        "They remain licensed under",
        "[CC-BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) with the",
        "KiCad Libraries exception, and ship with the attribution and license document",
        "that license requires. The exception keeps the license from extending to the",
        "design: this package's board, schematics and fabrication data are not CC-BY-SA.",
        "",
        "Copyright: the KiCad Library Team and the individual model authors.",
        "",
        "| File | sha256 |",
        "| --- | --- |",
        rows,
        "",
        "## KiCad Libraries License",
        "",
        "As published with the library files, <https://www.kicad.org/libraries/license/>:",
        "",
        license_text.rstrip("\n"),
    ]
    if any(tier != "kicad" for tier in bundle.origins.values()):
        lines += [
            "",
            "## Models from the exporting project",
            "",
            "Other files under `3dmodels/` come from the exporting project (its own",
            "generated or vendored bodies) or from a location its board names directly.",
            "kicad-tools asserts no license for them; `manifest.json` (`models.bundled`)",
            "lists each with its origin.",
        ]
    # A notice, not a body: deliberately absent from ``origins``.
    _unique(bundle.members, ATTRIBUTION_MEMBER, ("\n".join(lines) + "\n").encode("utf-8"))


def _add_project_notices(
    bundle: ModelBundle,
    copies: dict[int, tuple[str, str, Path]],
    members: dict[int, str],
) -> None:
    """Carry each project body's own license notice into the folder it ships in."""
    seen: set[tuple[Path, str]] = set()
    for index in sorted(members):
        _, tier, path = copies[index]
        if tier != "project":
            continue
        try:
            siblings = sorted(path.parent.iterdir())
        except OSError:  # pragma: no cover - unreadable directory
            continue
        folder = PurePosixPath(members[index]).parent
        for sibling in siblings:
            if not _is_notice_file(sibling) or (path.parent, sibling.name) in seen:
                continue
            seen.add((path.parent, sibling.name))
            try:
                data = sibling.read_bytes()
            except OSError:  # pragma: no cover - unreadable notice
                continue
            _unique(bundle.members, (folder / sibling.name).as_posix(), data)


def _is_notice_name(name: str) -> bool:
    stem = PurePosixPath(name).stem
    return bool(stem) and _NOTICE_NAME.match(stem) is not None


def _is_notice_file(path: Path) -> bool:
    """Whether *path* is a project body's own license or attribution notice file."""
    if path.is_symlink() or not path.is_file():
        return False
    return path.suffix.lower() in _NOTICE_SUFFIXES and _is_notice_name(path.name)
