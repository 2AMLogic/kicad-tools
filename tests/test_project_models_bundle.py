"""``kicad_project.zip`` ships the board's 3D bodies under ``3dmodels/`` (Issue #7688).

A packaged board that keeps ``${KICAD10_3DMODEL_DIR}/...`` refs is not
self-contained, and embedding is a non-goal (the ``embedded_files`` checksum
is undocumented). Both packagers -- ``kct export`` and ``kct readiness`` --
now copy every redistributable body the exporting host resolves into a
``3dmodels/`` folder beside the ``.kicad_pcb`` and rewrite the packaged
board's refs to ``${KIPRJMOD}/3dmodels/...``. The checked board is untouched.

The fixture ``library`` stands in for the host: two stock KiCad library
bodies and an LCSC cache, and nothing else.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import zipfile
from pathlib import Path

import pytest

from kicad_tools.cli import readiness_cmd
from kicad_tools.cli.check_cmd import _manifest_subcheck
from kicad_tools.cli.readiness_cmd import EngineRun
from kicad_tools.cli.runner import find_kicad_cli
from kicad_tools.export.manufacturing import (
    ManufacturingConfig,
    ManufacturingPackage,
    ManufacturingResult,
    _build_manifest,
    _create_project_zip,
    verify_manifest,
)
from kicad_tools.export.project_models import (
    ATTRIBUTION_MEMBER,
    BUNDLED_PREFIX,
    MODELS_DIR,
    NOT_BUNDLED_REASON,
    bundle_project_models,
    excluded_archive_members,
    model_variables,
    packaged_board_matches,
    restore_bundled_model_refs,
    unbundled_project_models,
)
from kicad_tools.pcb import model_audit
from kicad_tools.pcb.models3d_pinned import DATA_DIR
from tests.test_kct_readiness_cmd import FakeEngines
from tests.test_project_archive_identity_10108 import (
    CHECKED,
    ROOT,
    options_for,
    reseal,
    staged_design,
)

KICAD_VARS = (
    "KICAD10_3DMODEL_DIR",
    "KICAD9_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR",
    "KICAD7_3DMODEL_DIR",
    "KICAD6_3DMODEL_DIR",
)
RESISTOR = "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"
HEADER = (
    "${KICAD9_3DMODEL_DIR}/Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step"
)
OTHER_HEADER = "${KICAD10_3DMODEL_DIR}/Other.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step"
LCSC = "${KCT_LCSC_3D_DIR}/C2286.step"
MISSING = "${KICAD10_3DMODEL_DIR}/Connector_JST.3dshapes/JST_PH_B2B-PH-K_1x02_P2.00mm.step"
GENERATED = "${KIPRJMOD}/3dshapes/gen.step"
BUNDLED_RESISTOR = BUNDLED_PREFIX + "Resistor_SMD.3dshapes/R_0805_2012Metric.step"
BUNDLED_HEADER = BUNDLED_PREFIX + (
    "Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step"
)
_MODEL_RE = re.compile(r'\(model\s+"([^"]*)"')


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A host whose only model sources are three stock bodies and an LCSC cache."""
    stock = tmp_path / "3d" / "lib"
    for relative in (
        "Resistor_SMD.3dshapes/R_0805_2012Metric.step",
        "Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step",
        "Other.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step",
    ):
        body = stock / relative
        body.parent.mkdir(parents=True, exist_ok=True)
        body.write_bytes(f"ISO-10303-21 {relative}".encode())
    for var in KICAD_VARS:
        monkeypatch.setenv(var, str(stock))
    lcsc = tmp_path / "3d" / "lcsc"
    lcsc.mkdir()
    (lcsc / "C2286.step").write_bytes(b"ISO-10303-21 easyeda body")
    monkeypatch.setenv("KCT_LCSC_3D_DIR", str(lcsc))
    return stock


def board(*models: tuple[str, str | None]) -> str:
    """A board with one footprint per ``(reference, model ref)``; no ref, no model node."""
    footprints = []
    for reference, ref in models:
        node = ""
        if ref is not None:
            node = f'\t\t(model "{ref}"\n\t\t\t(offset (xyz 0 0 0))\n\t\t)\n'
        footprints.append(
            f'\t(footprint "Lib:Part"\n'
            f'\t\t(property "Reference" "{reference}" (at 0 0 0) (layer "F.SilkS"))\n'
            f"{node}\t)\n"
        )
    return "(kicad_pcb\n" + "".join(footprints) + ")\n"


def project(tmp_path: Path, text: str, name: str = "board") -> Path:
    pcb = tmp_path / name / "board.kicad_pcb"
    pcb.parent.mkdir(parents=True)
    pcb.write_text(text)
    pcb.with_suffix(".kicad_pro").write_text("{}\n")
    return pcb


def with_models(text: str, *refs: str | None) -> str:
    """Give the n-th footprint of a KiCad-written board the n-th model *ref*."""
    marker = "\t\t(embedded_fonts no)\n"
    cursor = 0
    for ref in refs:
        index = text.index(marker, cursor)
        node = "" if ref is None else f'\t\t(model "{ref}"\n\t\t\t(offset (xyz 0 0 0))\n\t\t)\n'
        text = text[:index] + node + text[index:]
        cursor = index + len(node) + len(marker)
    return text


def model_design(tmp_path: Path, *refs: str | None) -> Path:
    """A readiness board tree whose design carries the given model refs on R1, R2, ..."""
    board_dir = staged_design(tmp_path)
    pcb = board_dir / "output" / CHECKED[0]
    pcb.write_text(with_models(pcb.read_text(), *refs))
    return board_dir


class KeepBoardEngines(FakeEngines):
    """The readiness test engines, minus the refill stub that overwrites the board."""

    def refill(self, pcb: Path) -> EngineRun:
        self.calls.append("refill")
        return EngineRun(ok=True)


def generate(board: Path, *extra: str) -> int:
    """``kct readiness --generate`` with the board kept as written; asserts it is READY."""
    code = readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--generate", "--pcb-only", *extra],
        engines=KeepBoardEngines(board).bundle(),
    )
    report = board / "output" / ("readiness-attempt/readiness.json" if code else "readiness.json")
    blockers = json.loads(report.read_text()).get("blockers") if report.is_file() else None
    assert code == 0, blockers
    return code


def verify(board: Path, *extra: str) -> int:
    return readiness_cmd.main(
        [str(board), "--mfr", "jlcpcb", "--verify", "--pcb-only", *extra],
        engines=KeepBoardEngines(board).bundle(),
    )


def members(archive: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(archive) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def refs_of(data: bytes) -> list[str]:
    return _MODEL_RE.findall(data.decode())


def bodies_of(shipped: dict[str, bytes]) -> dict[str, bytes]:
    """The ``3dmodels/`` members of *shipped* that are bodies, keyed by name under the folder."""
    return {
        name.removeprefix(MODELS_DIR + "/"): data
        for name, data in shipped.items()
        if name.startswith(MODELS_DIR + "/") and not name.endswith(".md")
    }


# ---------------------------------------------------------------------------
# kct export: the archive
# ---------------------------------------------------------------------------


def test_every_resolved_ref_points_into_the_archive_and_its_body_ships(library, tmp_path):
    pcb = project(
        tmp_path,
        board(
            ("R1", RESISTOR),
            ("R2", RESISTOR),
            ("J1", HEADER),
            ("U1", LCSC),
            ("D1", MISSING),
            ("G1", GENERATED),
            ("X1", "kicad-embed://already-in-the-board.step"),
        ),
    )
    (pcb.parent / "3dshapes").mkdir()
    (pcb.parent / "3dshapes" / "gen.step").write_bytes(b"ISO-10303-21 generated body")
    checked = pcb.read_bytes()
    out = tmp_path / "bundle"
    out.mkdir()

    archive = _create_project_zip(pcb, out)

    shipped = members(archive)
    assert pcb.read_bytes() == checked  # the checked board is never modified
    assert refs_of(shipped["board.kicad_pcb"]) == [
        BUNDLED_RESISTOR,
        BUNDLED_RESISTOR,
        BUNDLED_HEADER,
        LCSC,
        MISSING,
        BUNDLED_PREFIX + "3dshapes/gen.step",
        "kicad-embed://already-in-the-board.step",
    ]
    # Two footprints share one body: one copy ships, under one stable name.
    assert bodies_of(shipped) == {
        "Resistor_SMD.3dshapes/R_0805_2012Metric.step": (
            b"ISO-10303-21 Resistor_SMD.3dshapes/R_0805_2012Metric.step"
        ),
        "Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step": (
            b"ISO-10303-21 Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step"
        ),
        "3dshapes/gen.step": b"ISO-10303-21 generated body",
    }
    assert ATTRIBUTION_MEMBER in shipped


def test_manifest_reports_dangling_and_excluded_refs_and_package_growth(library, tmp_path):
    pcb = project(tmp_path, board(("R1", RESISTOR), ("U1", LCSC), ("D1", MISSING), ("E1", "")))
    out = tmp_path / "bundle"
    out.mkdir()
    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)
    archive = _create_project_zip(pcb, out, models=bundle)

    result = ManufacturingResult(
        output_dir=out, project_zip_path=archive, manifest_path=out / "manifest.json"
    )
    result.models = bundle.to_dict()
    models = _build_manifest(result, pcb, "jlcpcb")["models"]

    assert models["dir"] == MODELS_DIR
    assert models["counts"] == {"bundled": 1, "dangling": 2, "excluded": 1, "embedded": 0}
    assert [(entry["path"], entry["refs"], entry["reason"]) for entry in models["dangling"]] == [
        (MISSING, ["D1"], "model file not found"),
        ("", ["E1"], "empty model path"),
    ]
    assert [(entry["path"], entry["refs"]) for entry in models["excluded"]] == [(LCSC, ["U1"])]
    assert "never redistributed" in models["excluded"][0]["reason"]
    (body,) = models["bundled"]
    assert body["member"] == f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"
    assert body["source"] == "kicad"
    assert body["origins"] == [RESISTOR]
    assert body["refs"] == ["R1"]
    assert body["sha256"] == hashlib.sha256(bundle.members[body["member"]]).hexdigest()
    assert body["size"] == len(bundle.members[body["member"]])
    # Per-board growth: what the bundle adds to the package, raw and as packed in the ZIP.
    packed = sum(
        info.compress_size
        for info in zipfile.ZipFile(archive).infolist()
        if info.filename.startswith(MODELS_DIR + "/")
    )
    assert models["size_bytes"] == bundle.size_bytes
    assert models["growth_bytes"] == packed
    assert 0 < packed < models["size_bytes"]


def test_kicad_library_bodies_ship_with_their_license_and_attribution(library, tmp_path):
    pcb = project(tmp_path, board(("R1", RESISTOR)))
    out = tmp_path / "bundle"
    out.mkdir()

    shipped = members(_create_project_zip(pcb, out))

    notice = shipped[ATTRIBUTION_MEMBER].decode()
    body = shipped[f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"]
    assert (DATA_DIR / "KICAD_LIBRARIES_LICENSE.md").read_text().rstrip("\n") in notice
    assert "https://creativecommons.org/licenses/by-sa/4.0/" in notice
    assert "https://gitlab.com/kicad/libraries/kicad-packages3D" in notice
    assert (
        f"| `{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step` |"
        f" `{hashlib.sha256(body).hexdigest()}` |"
    ) in notice
    assert body == (library / "Resistor_SMD.3dshapes" / "R_0805_2012Metric.step").read_bytes()


def test_project_bodies_ship_alone_with_their_own_notice(library, tmp_path):
    pcb = project(tmp_path, board(("G1", GENERATED), ("G2", "3dshapes/second.step")))
    shapes = pcb.parent / "3dshapes"
    shapes.mkdir()
    (shapes / "gen.step").write_bytes(b"ISO-10303-21 generated body")
    (shapes / "second.step").write_bytes(b"ISO-10303-21 a second body")
    (shapes / "LICENSE.md").write_text("Our own bodies, MIT.\n")
    out = tmp_path / "bundle"
    out.mkdir()

    shipped = members(_create_project_zip(pcb, out))

    # No KiCad library body, so no KiCad attribution; the project's own notice travels.
    assert sorted(name for name in shipped if name.startswith(MODELS_DIR + "/")) == [
        f"{MODELS_DIR}/3dshapes/LICENSE.md",
        f"{MODELS_DIR}/3dshapes/gen.step",
        f"{MODELS_DIR}/3dshapes/second.step",
    ]
    assert shipped[f"{MODELS_DIR}/3dshapes/LICENSE.md"] == b"Our own bodies, MIT.\n"
    assert set(refs_of(shipped["board.kicad_pcb"])) == {
        BUNDLED_PREFIX + "3dshapes/gen.step",
        BUNDLED_PREFIX + "3dshapes/second.step",
    }


def test_same_file_name_in_two_libraries_keeps_two_members(library, tmp_path):
    pcb = project(tmp_path, board(("J1", HEADER), ("J2", OTHER_HEADER)))
    out = tmp_path / "bundle"
    out.mkdir()

    shipped = members(_create_project_zip(pcb, out))

    assert sorted(bodies_of(shipped)) == [
        "Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step",
        "Other.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step",
    ]
    assert refs_of(shipped["board.kicad_pcb"]) == [
        BUNDLED_HEADER,
        BUNDLED_PREFIX + "Other.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step",
    ]


def test_bodies_that_would_share_a_name_each_keep_their_own(tmp_path):
    first, second = tmp_path / "a" / "x.step", tmp_path / "b" / "x.step"
    for path, text in ((first, "first body"), (second, "second body")):
        path.parent.mkdir(parents=True)
        path.write_text(f"ISO-10303-21 {text}")
    pcb = project(tmp_path, board(("V1", str(first)), ("V2", str(second))))

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    names = sorted(bundle.members)
    # Neither body wins the plain name; each is filed under its own content digest.
    assert names == sorted(
        f"{MODELS_DIR}/x-{hashlib.sha256(data).hexdigest()[:8]}.step"
        for data in bundle.members.values()
    )
    assert len(set(names)) == 2
    assert [ref.report for ref in bundle.refs] == ["", ""]
    assert {bundle.origins[name] for name in names} == {"other"}
    assert set(refs_of(bundle.pcb)) == {
        BUNDLED_PREFIX + name.removeprefix(MODELS_DIR + "/") for name in names
    }


def test_identical_content_under_two_names_ships_once(library, tmp_path):
    copy = library / "Resistor_SMD.3dshapes" / "R_0805_copy.step"
    copy.write_bytes((library / "Resistor_SMD.3dshapes" / "R_0805_2012Metric.step").read_bytes())
    pcb = project(
        tmp_path,
        board(("R1", RESISTOR), ("R2", RESISTOR.replace("R_0805_2012Metric", "R_0805_copy"))),
    )

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert [ref.member for ref in bundle.refs] == [
        f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step",
        f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step",
    ]
    assert sorted(bodies_of(bundle.members)) == ["Resistor_SMD.3dshapes/R_0805_2012Metric.step"]


def test_refs_already_project_relative_resolve_inside_the_package(library, tmp_path):
    """A body already under ``3dmodels/`` stays; one elsewhere in the project moves there."""
    pcb = project(
        tmp_path, board(("G1", f"${{KIPRJMOD}}/{MODELS_DIR}/in-place.step"), ("G2", GENERATED))
    )
    (pcb.parent / MODELS_DIR).mkdir()
    (pcb.parent / MODELS_DIR / "in-place.step").write_bytes(b"ISO-10303-21 already placed")
    (pcb.parent / "3dshapes").mkdir()
    (pcb.parent / "3dshapes" / "gen.step").write_bytes(b"ISO-10303-21 generated body")
    out = tmp_path / "bundle"
    out.mkdir()

    shipped = members(_create_project_zip(pcb, out))

    assert refs_of(shipped["board.kicad_pcb"]) == [
        f"${{KIPRJMOD}}/{MODELS_DIR}/in-place.step",
        BUNDLED_PREFIX + "3dshapes/gen.step",
    ]
    assert shipped[f"{MODELS_DIR}/in-place.step"] == b"ISO-10303-21 already placed"
    assert shipped[f"{MODELS_DIR}/3dshapes/gen.step"] == b"ISO-10303-21 generated body"


def test_project_ref_through_a_symlink_out_of_the_project_is_excluded(library, tmp_path):
    pcb = project(tmp_path, board(("G1", GENERATED)))
    (pcb.parent / "3dshapes").mkdir()
    outside = tmp_path / "elsewhere" / "gen.step"
    outside.parent.mkdir()
    outside.write_bytes(b"ISO-10303-21 someone else's body")
    (pcb.parent / "3dshapes" / "gen.step").symlink_to(outside)
    out = tmp_path / "bundle"
    out.mkdir()

    archive = _create_project_zip(pcb, out)
    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert not [name for name in members(archive) if name.startswith(MODELS_DIR + "/")]
    assert [(ref.report, ref.reason) for ref in bundle.refs] == [
        ("excluded", "resolves outside the project through a symlink")
    ]


def test_a_plan_that_cannot_be_made_leaves_the_archive_as_it_was(
    library, tmp_path, monkeypatch, caplog
):
    """Bodies are render metadata: a bundling fault must not cost an export its ZIP."""
    pcb = project(tmp_path, board(("R1", RESISTOR)))
    out = tmp_path / "bundle"
    out.mkdir()

    def refuse(_pcb_path):
        raise RuntimeError("model library unreadable")

    monkeypatch.setattr("kicad_tools.export.project_models.model_variables", refuse)
    archive = _create_project_zip(pcb, out)

    assert set(members(archive)) == {"board.kicad_pcb", "board.kicad_pro"}
    assert members(archive)["board.kicad_pcb"] == pcb.read_bytes()
    assert "3D models were not bundled into the project ZIP: model library unreadable" in (
        caplog.text
    )


def test_a_board_without_model_refs_adds_nothing_to_the_archive(library, tmp_path):
    pcb = project(tmp_path, board(("R1", None)))
    out = tmp_path / "bundle"
    out.mkdir()

    assert set(members(_create_project_zip(pcb, out))) == {"board.kicad_pcb", "board.kicad_pro"}
    assert bundle_project_models(pcb.read_bytes(), pcb_path=pcb).to_dict() == {
        "dir": MODELS_DIR,
        "counts": {"bundled": 0, "dangling": 0, "excluded": 0, "embedded": 0},
        "size_bytes": 0,
    }


def test_readme_tells_the_recipient_what_the_project_zip_carries(library, tmp_path):
    pcb = project(tmp_path, board(("R1", RESISTOR), ("U1", LCSC), ("D1", MISSING)))
    out = tmp_path / "bundle"
    out.mkdir()
    package = ManufacturingPackage(
        pcb_path=pcb,
        schematic_path=None,
        manufacturer="generic",
        config=ManufacturingConfig(output_dir=out),
    )
    result = ManufacturingResult(output_dir=out, project_zip_path=out / "kicad_project.zip")
    result.models = bundle_project_models(pcb.read_bytes(), pcb_path=pcb).to_dict()

    package._generate_readme(out, result)

    readme = (out / "README.txt").read_text()
    assert "3D models in the editable project:" in readme
    assert "1 body file(s) ship under 3dmodels/ in kicad_project.zip" in readme
    assert "1 model ref(s) name a file that exists nowhere" in readme
    assert "1 model ref(s) were not bundled" in readme
    assert "manifest.json (models.dangling)" in readme

    # A board with nothing to bundle, miss or exclude keeps its README.
    bare = project(tmp_path, board(("R1", None)), name="bare")
    result.models = bundle_project_models(bare.read_bytes(), pcb_path=bare).to_dict()
    package._generate_readme(out, result)
    assert "3D models" not in (out / "README.txt").read_text()


# ---------------------------------------------------------------------------
# Provenance: the packaged board maps back onto the checked one, without a model library
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bare", [False, True], ids=["quoted", "bare"])
def test_bundled_refs_restore_the_checked_board_byte_for_byte(library, tmp_path, bare):
    text = board(("R1", RESISTOR))
    if bare:
        text = text.replace(f'(model "{RESISTOR}"', f"(model {RESISTOR}")
    pcb = project(tmp_path, text)
    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert bundle.pcb != pcb.read_bytes()
    bindings = bundle.to_dict()["bindings"]
    assert packaged_board_matches(bundle.pcb, pcb.read_bytes(), bindings)
    restored = restore_bundled_model_refs(bundle.pcb, bindings)
    assert restored.data == pcb.read_bytes()
    assert (
        restored.rewritten
        == restored.referenced
        == frozenset({"Resistor_SMD.3dshapes/R_0805_2012Metric.step"})
    )
    # Re-applying the plan to the packaged board changes nothing.
    assert bundle.rewrite(bundle.pcb) == bundle.pcb


def test_only_the_bundled_refs_may_differ_from_the_checked_board():
    checked = board(("R1", RESISTOR), ("R2", GENERATED)).encode()
    packaged = board(("R1", BUNDLED_PREFIX + "a.step"), ("R2", GENERATED)).encode()
    bindings = [
        {"node": 0, "reference": "R1", "ref": RESISTOR, "quoted": True, "member": "3dmodels/a.step"}
    ]
    assert packaged_board_matches(packaged, checked, bindings)
    # Without the export's record nothing maps a bundled ref back.
    assert not packaged_board_matches(packaged, checked, None)

    assert not packaged_board_matches(packaged.replace(b'"R2"', b'"R9"'), checked, bindings)
    # A ref moved somewhere other than the bundle is not this packaging's doing.
    elsewhere = packaged.replace(BUNDLED_PREFIX.encode(), b"${KIPRJMOD}/elsewhere/")
    assert not packaged_board_matches(elsewhere, checked, bindings)
    assert restore_bundled_model_refs(elsewhere, bindings).rewritten == frozenset()


def test_model_source_tiers(tmp_path):
    inside, outside = tmp_path / "p" / "body.step", tmp_path / "vendor" / "body.step"
    for path in (inside, outside):
        path.parent.mkdir(parents=True)
    project_dir = inside.parent

    assert model_audit.model_source(RESISTOR) == "kicad"
    assert model_audit.model_source("${KIPRJMOD}/3dshapes/gen.step", inside, project_dir) == (
        "project"
    )
    assert model_audit.model_source("3dshapes/gen.step", inside, project_dir) == "project"
    assert model_audit.model_source(str(outside), outside, project_dir) == "other"
    assert model_audit.model_source("~/models/body.step") == "other"
    assert model_audit.model_source("${MY_MODELS}/body.step") == "other"
    assert model_audit.model_source(LCSC) == "lcsc"
    assert model_audit.model_source("${KIPRJMOD}/3dshapes/C2286.step") == "lcsc"
    assert model_audit.model_source("/home/me/easyeda/C2286.step") == "lcsc"
    assert model_audit.model_source("kicad-embed://x.step") is None
    assert model_audit.model_source("") is None


def test_pinned_subset_stands_in_for_a_library_the_host_lacks(library, tmp_path, monkeypatch):
    pcb = project(tmp_path, board(("R1", RESISTOR)))
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    monkeypatch.setattr(model_audit, "resolve_pinned_model_dir", lambda: pinned)
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(tmp_path / "not-installed"))
    monkeypatch.setenv("KICAD9_3DMODEL_DIR", str(library))

    variables = model_variables(pcb)

    assert variables["KICAD10_3DMODEL_DIR"] == str(pinned)
    assert variables["KICAD9_3DMODEL_DIR"] == str(library)
    assert variables["KIPRJMOD"] == str(pcb.parent.resolve())


# ---------------------------------------------------------------------------
# --no-project-models: a package that pins "no bodies", whatever the host
# resolves (Issue #11919)
# ---------------------------------------------------------------------------

UNBUNDLED = board(
    ("R1", RESISTOR),
    ("J1", HEADER),
    ("U1", LCSC),
    ("G1", GENERATED),
    ("X1", "kicad-embed://in-board.step"),
)


def test_an_export_without_project_models_ships_the_checked_board_verbatim(
    library, tmp_path, monkeypatch
):
    """Nothing is resolved, so the archive is the same on a host that holds every body."""
    pcb = project(tmp_path, UNBUNDLED)
    (pcb.parent / "3dshapes").mkdir()
    (pcb.parent / "3dshapes" / "gen.step").write_bytes(b"ISO-10303-21 generated body")
    checked = pcb.read_bytes()
    out = tmp_path / "bundle"
    out.mkdir()
    config = ManufacturingConfig(output_dir=out, bundle_project_models=False)
    package = ManufacturingPackage(
        pcb_path=pcb,
        schematic_path=None,
        manufacturer="generic",
        config=config,
    )

    # The default would have shipped two stock bodies and the project's own.
    resolved = bundle_project_models(checked, pcb_path=pcb)
    assert resolved.pcb != checked and len(resolved.members) == 4  # + ATTRIBUTION.md

    def no_library(*args, **kwargs):
        raise AssertionError("an export without project models resolved a ref")

    monkeypatch.setattr(model_audit, "classify_ref", no_library)
    monkeypatch.setattr(model_audit, "resolve_pinned_model_dir", no_library)
    plan = package._model_bundle(ManufacturingResult(output_dir=out), config)

    assert plan.pcb == checked and plan.members == {} and plan.rewrites == {}

    archive = _create_project_zip(pcb, out, models=plan)
    assert members(archive) == {"board.kicad_pcb": checked, "board.kicad_pro": b"{}\n"}

    report = plan.to_dict()
    assert report["counts"] == {"bundled": 0, "dangling": 0, "excluded": 4, "embedded": 1}
    assert [(entry["path"], entry["refs"], entry["reason"]) for entry in report["excluded"]] == [
        (RESISTOR, ["R1"], NOT_BUNDLED_REASON),
        (HEADER, ["J1"], NOT_BUNDLED_REASON),
        (LCSC, ["U1"], NOT_BUNDLED_REASON),
        (GENERATED, ["G1"], NOT_BUNDLED_REASON),
    ]
    assert "bindings" not in report and report["size_bytes"] == 0
    # No body ships and no ref was rewritten: nothing for a verifier to map back.
    assert packaged_board_matches(members(archive)["board.kicad_pcb"], checked, None)
    assert unbundled_project_models(checked).to_dict() == report

    shipped = ManufacturingResult(output_dir=out, project_zip_path=archive)
    shipped.models = report
    package._generate_readme(out, shipped)
    readme = (out / "README.txt").read_text()
    assert "3D models in the editable project:" in readme
    assert "4 model ref(s) were not bundled" in readme
    assert "manifest.json (models.excluded) says why" in readme
    assert "ship under 3dmodels/" not in readme


def test_a_board_without_model_refs_is_untouched_by_the_policy(library, tmp_path):
    pcb = project(tmp_path, board(("R1", None)))
    plan = unbundled_project_models(pcb.read_bytes())

    assert plan.to_dict() == {
        "dir": MODELS_DIR,
        "counts": {"bundled": 0, "dangling": 0, "excluded": 0, "embedded": 0},
        "size_bytes": 0,
    }


def test_run_export_passes_no_project_models_into_the_config(tmp_path, monkeypatch):
    from kicad_tools.cli import export_cmd

    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("(kicad_pcb)")
    seen: dict[str, object] = {}

    def spy(*args, **kwargs):
        seen.update(kwargs)
        raise StopIteration

    monkeypatch.setattr(export_cmd, "build_manufacturing_config", spy)
    args = export_cmd.build_parser().parse_args([str(pcb), "--no-project-models"])
    with pytest.raises(StopIteration):
        export_cmd.run_export(args)
    assert seen["bundle_project_models"] is False

    args = export_cmd.build_parser().parse_args([str(pcb)])
    with pytest.raises(StopIteration):
        export_cmd.run_export(args)
    assert seen["bundle_project_models"] is True


# ---------------------------------------------------------------------------
# kct readiness: generate, then verify on a host that resolves nothing
# ---------------------------------------------------------------------------


def test_readiness_bundles_bodies_and_verifies_without_a_model_library(
    library, tmp_path, monkeypatch
):
    board_dir = model_design(tmp_path, RESISTOR, HEADER)
    output = board_dir / "output"
    generate(board_dir, "--sch", str(output / ROOT))
    bundle = output / "manufacturing"

    shipped = members(bundle / "kicad_project.zip")
    board_member = next(name for name in shipped if name.endswith(".kicad_pcb"))
    assert set(refs_of(shipped[board_member])) == {BUNDLED_RESISTOR, BUNDLED_HEADER}
    assert (
        shipped[f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"]
        == (library / "Resistor_SMD.3dshapes" / "R_0805_2012Metric.step").read_bytes()
    )
    assert ATTRIBUTION_MEMBER in shipped
    assert (output / CHECKED[0]).read_text().count(RESISTOR) == 1  # the source keeps its ref

    models = json.loads((bundle / "manifest.json").read_text())["models"]
    assert models["counts"] == {"bundled": 2, "dangling": 0, "excluded": 0, "embedded": 0}
    assert models["growth_bytes"] > 0
    assert verify_manifest(bundle / "manifest.json") == []
    assert _manifest_subcheck(output / CHECKED[0]).status == "PASSED"

    # Verification resolves nothing: it holds once the host has no model library at all.
    for var in KICAD_VARS:
        monkeypatch.setenv(var, str(tmp_path / "uninstalled"))
    assert verify(board_dir, "--sch", str(output / ROOT)) == 0


def test_readiness_lists_dangling_refs_in_the_manifest_and_leaves_them_in_the_board(
    library, tmp_path
):
    board_dir = model_design(tmp_path, RESISTOR, MISSING)
    output = board_dir / "output"
    generate(board_dir, "--sch", str(output / ROOT))
    bundle = output / "manufacturing"

    models = json.loads((bundle / "manifest.json").read_text())["models"]
    assert models["counts"] == {"bundled": 1, "dangling": 1, "excluded": 0, "embedded": 0}
    assert [(entry["path"], entry["refs"]) for entry in models["dangling"]] == [(MISSING, ["R2"])]
    shipped = members(bundle / "kicad_project.zip")
    board_member = next(name for name in shipped if name.endswith(".kicad_pcb"))
    assert refs_of(shipped[board_member]) == [BUNDLED_RESISTOR, MISSING]


def edit_packaged_board(shipped: dict[str, bytes], old: bytes, new: bytes) -> None:
    for name, data in shipped.items():
        if name.endswith(".kicad_pcb"):
            shipped[name] = data.replace(old, new)


@pytest.mark.parametrize(
    "tamper, problem",
    [
        (
            lambda shipped: shipped.pop(
                f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"
            ),
            "which is absent from kicad_project.zip",
        ),
        (
            lambda shipped: shipped.update({f"{MODELS_DIR}/orphan.step": b"ISO-10303-21"}),
            "is referenced by no model",
        ),
        (
            lambda shipped: edit_packaged_board(shipped, b'"R1"', b'"R9"'),
            "differs from the checked source",
        ),
    ],
    ids=["missing-body", "orphan-body", "board-edited"],
)
def test_verify_rejects_an_archive_whose_bundle_does_not_match_the_board(
    library, tmp_path, tamper, problem
):
    board_dir = model_design(tmp_path, RESISTOR)
    output = board_dir / "output"
    generate(board_dir, "--sch", str(output / ROOT))
    options = options_for(board_dir, "--sch", str(output / ROOT))

    reseal(options, tamper)

    assert any(problem in line for line in readiness_cmd._verify_project_provenance(options))
    assert verify(board_dir, "--sch", str(output / ROOT)) != 0
    # ``kct check``'s manifest sub-check compares the archived board with the checked one, so
    # only an edit to the board reaches it; the bundle's own consistency is readiness'.
    expected = "FAILED" if problem == "differs from the checked source" else "PASSED"
    assert _manifest_subcheck(output / CHECKED[0]).status == expected


def test_kct_check_accepts_the_bundled_archive_and_rejects_an_edited_board(library, tmp_path):
    board_dir = model_design(tmp_path, RESISTOR)
    output = board_dir / "output"
    generate(board_dir, "--sch", str(output / ROOT))
    assert _manifest_subcheck(output / CHECKED[0]).status == "PASSED"

    edited = output / CHECKED[0]
    edited.write_text(edited.read_text().replace('"R1"', '"R9"'))

    assert _manifest_subcheck(edited).status == "FAILED"


# ---------------------------------------------------------------------------
# Review findings on 6ad09a0b6 (#11641)
# ---------------------------------------------------------------------------

LCSC_BODY = b"ISO-10303-21 easyeda body"


def whole_zip_has_no_lcsc_body(archive: Path) -> None:
    shipped = members(archive)
    assert not [name for name, data in shipped.items() if data == LCSC_BODY], list(shipped)
    assert not [name for name in shipped if name.endswith("C2286.step")], list(shipped)


def test_an_lcsc_body_in_a_library_folder_never_ships_from_export(library, tmp_path):
    pcb = project(tmp_path, board(("U1", "${KIPRJMOD}/Vendor.3dshapes/C2286.step")))
    vendor = pcb.parent / "Vendor.3dshapes"
    vendor.mkdir()
    (vendor / "C2286.step").write_bytes(LCSC_BODY)
    (vendor / "Other.step").write_bytes(b"ISO-10303-21 plain project body")
    out = tmp_path / "bundle"
    out.mkdir()

    archive = _create_project_zip(pcb, out)

    whole_zip_has_no_lcsc_body(archive)
    # A library member that is not an LCSC body still ships.
    assert "Vendor.3dshapes/Other.step" in members(archive)


@pytest.mark.parametrize("where", ["models/C2286.step", "Vendor.3dshapes/C2286.step"])
def test_an_lcsc_body_never_ships_from_readiness_and_verifies(library, tmp_path, where):
    board_dir = model_design(tmp_path, f"${{KIPRJMOD}}/{where}", RESISTOR)
    output = board_dir / "output"
    body = output / where
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_bytes(LCSC_BODY)
    generate(board_dir, "--sch", str(output / ROOT))

    archive = output / "manufacturing" / "kicad_project.zip"
    whole_zip_has_no_lcsc_body(archive)
    models = json.loads((output / "manufacturing" / "manifest.json").read_text())["models"]
    assert models["counts"]["excluded"] == 1
    assert verify(board_dir, "--sch", str(output / ROOT)) == 0

    # A package that carries one anyway fails verification.
    options = options_for(board_dir, "--sch", str(output / ROOT))
    reseal(options, lambda shipped: shipped.update({where: LCSC_BODY}))
    assert any(
        "excluded EasyEDA/LCSC body" in p for p in readiness_cmd._verify_project_provenance(options)
    )


def test_recorded_lcsc_provenance_excludes_a_project_body(library, tmp_path):
    pcb = project(tmp_path, board(("U1", GENERATED), ("G1", "${KIPRJMOD}/3dshapes/gen2.wrl")))
    shapes = pcb.parent / "3dshapes"
    shapes.mkdir()
    (shapes / "gen.step").write_bytes(b"ISO-10303-21 fetched elsewhere")
    (shapes / "gen.meta.json").write_text(json.dumps({"source": "lcsc"}))
    # No sidecar: the body's bytes equal one in the LCSC cache.
    (shapes / "gen2.wrl").write_bytes(LCSC_BODY)
    (library.parent / "lcsc" / "C9.wrl").write_bytes(LCSC_BODY)

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert [ref.report for ref in bundle.refs] == ["excluded", "excluded"]
    assert bundle.to_dict()["counts"]["bundled"] == 0
    assert not bodies_of(bundle.members)


def test_only_a_3d_body_file_is_copied(library, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("not a model")
    pcb = project(tmp_path, board(("U1", str(secret)), ("U2", "${KIPRJMOD}/notes.txt")))
    (pcb.parent / "notes.txt").write_text("notes")
    escape = "${KICAD10_3DMODEL_DIR}/../../secret.txt"
    pcb.write_text(board(("U1", str(secret)), ("U2", "${KIPRJMOD}/notes.txt"), ("U3", escape)))

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert [ref.report for ref in bundle.refs] == ["excluded"] * 3
    assert not bundle.members
    assert bundle.pcb == pcb.read_bytes()


def test_a_kicad_ref_that_leaves_the_library_is_not_copied(library, tmp_path):
    stray = library.parent / "stray.step"
    stray.write_bytes(b"ISO-10303-21 stray")
    pcb = project(tmp_path, board(("U1", "${KICAD10_3DMODEL_DIR}/../stray.step")))

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert bundle.refs[0].report == "excluded"
    assert not bundle.members


def test_a_checked_model_ref_edited_after_packaging_fails_the_freshness_checks(library, tmp_path):
    board_dir = model_design(tmp_path, RESISTOR, RESISTOR)
    output = board_dir / "output"
    generate(board_dir, "--sch", str(output / ROOT))
    assert _manifest_subcheck(output / CHECKED[0]).status == "PASSED"

    pcb = output / CHECKED[0]
    pcb.write_text(pcb.read_text().replace(RESISTOR, HEADER, 1))  # only one model reference changes

    assert _manifest_subcheck(pcb).status == "FAILED"
    options = options_for(board_dir, "--sch", str(output / ROOT))
    assert any(
        "differs from the checked source" in p
        for p in readiness_cmd._verify_project_provenance(options)
    )


def test_a_synced_cache_serves_a_host_with_no_model_variable_set(library, tmp_path, monkeypatch):
    pinned = tmp_path / "pinned"
    for relative in ("Resistor_SMD.3dshapes/R_0805_2012Metric.step",):
        (pinned / relative).parent.mkdir(parents=True)
        (pinned / relative).write_bytes(b"ISO-10303-21 pinned resistor")
    monkeypatch.setattr(model_audit, "resolve_pinned_model_dir", lambda: pinned)
    for var in KICAD_VARS:
        monkeypatch.delenv(var, raising=False)
    pcb = project(tmp_path, board(("R1", RESISTOR)))

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert bundle.to_dict()["counts"] == {"bundled": 1, "dangling": 0, "excluded": 0, "embedded": 0}
    assert bundle.members[f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"] == (
        b"ISO-10303-21 pinned resistor"
    )
    assert ATTRIBUTION_MEMBER in bundle.members


@pytest.mark.parametrize("project_first", [True, False], ids=["project-first", "kicad-first"])
def test_identical_bytes_from_project_and_kicad_keep_the_attribution(
    library, tmp_path, project_first
):
    same = (library / "Resistor_SMD.3dshapes" / "R_0805_2012Metric.step").read_bytes()
    refs = [("P1", "${KIPRJMOD}/3dshapes/mine.step"), ("R1", RESISTOR)]
    pcb = project(tmp_path, board(*(refs if project_first else refs[::-1])))
    (pcb.parent / "3dshapes").mkdir()
    (pcb.parent / "3dshapes" / "mine.step").write_bytes(same)

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert ATTRIBUTION_MEMBER in bundle.members
    assert "kicad" in set(bundle.origins.values())
    entry = next(
        e for e in bundle.to_dict()["bundled"] if e["sha256"] == hashlib.sha256(same).hexdigest()
    )
    assert entry["source"] == "kicad"
    assert entry["sources"] == ["kicad", "project"]
    assert hashlib.sha256(same).hexdigest() in bundle.members[ATTRIBUTION_MEMBER].decode()


def test_collapsed_line_breaks_do_not_hide_the_models(library, tmp_path):
    text = board(("R1", RESISTOR), ("J1", HEADER))
    collapsed = re.sub(r"\s+", " ", text)
    assert "\n" not in collapsed
    pcb = project(tmp_path, collapsed)

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert bundle.to_dict()["counts"]["bundled"] == 2
    assert set(refs_of(bundle.pcb)) == {BUNDLED_RESISTOR, BUNDLED_HEADER}
    assert packaged_board_matches(bundle.pcb, pcb.read_bytes(), bundle.to_dict()["bindings"])


# ---------------------------------------------------------------------------
# Native DRC: model refs are not copper
# ---------------------------------------------------------------------------


def test_native_drc_of_the_packaged_board_equals_the_checked_board(library, tmp_path):
    cli = find_kicad_cli()
    if cli is None:
        pytest.skip("kicad-cli not installed")
    board_dir = model_design(tmp_path, RESISTOR, HEADER)
    output = board_dir / "output"
    generate(board_dir, "--sch", str(output / ROOT))
    extracted = tmp_path / "recipient"
    with zipfile.ZipFile(output / "manufacturing" / "kicad_project.zip") as zf:
        zf.extractall(extracted)

    def violations(pcb: Path) -> list[tuple]:
        report = pcb.with_suffix(".drc.json")
        subprocess.run(
            [
                str(cli),
                "pcb",
                "drc",
                "--format",
                "json",
                "--severity-all",
                "-o",
                str(report),
                str(pcb),
            ],
            capture_output=True,
            text=True,
            timeout=180,
            check=True,
        )
        data = json.loads(report.read_text())
        # kicad-cli reports one board either flat or per sheet, by release.
        sheets = data.get("sheets", [data])
        return sorted(
            (v["type"], v["severity"], v["description"])
            for sheet in sheets
            for v in sheet["violations"]
        )

    packaged = extracted / "board.kicad_pcb"
    assert packaged.read_bytes() != (output / CHECKED[0]).read_bytes()
    assert violations(packaged) == violations(output / CHECKED[0])


# ---------------------------------------------------------------------------
# Review round: supplier VRML, absolute library refs, readiness inventory
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", [".step", ".stp", ".wrl", ".vrml"])
def test_a_supplier_numbered_body_is_excluded_in_every_supported_suffix(library, tmp_path, suffix):
    name = f"C2286{suffix}"
    pcb = project(tmp_path, board(("U1", f"${{KIPRJMOD}}/models/{name}")))
    (pcb.parent / "models").mkdir()
    (pcb.parent / "models" / name).write_bytes(b"#VRML V2.0 utf8 supplier body")

    bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb)

    assert [ref.report for ref in bundle.refs] == ["excluded"]
    assert not bodies_of(bundle.members)
    assert model_audit.model_source(f"${{KIPRJMOD}}/models/{name}") == "lcsc"
    # The final archive inspection applies the same test to every body suffix.
    assert excluded_archive_members({f"3dmodels/models/{name}": b"x"})


def test_a_supplier_vrml_never_ships_from_readiness(library, tmp_path):
    board_dir = model_design(tmp_path, "${KIPRJMOD}/models/C2286.vrml", RESISTOR)
    output = board_dir / "output"
    (output / "models").mkdir()
    (output / "models" / "C2286.vrml").write_bytes(b"#VRML V2.0 utf8 supplier body")
    generate(board_dir, "--sch", str(output / ROOT))

    shipped = members(output / "manufacturing" / "kicad_project.zip")
    assert not [name for name in shipped if name.endswith(".vrml")], list(shipped)
    models = json.loads((output / "manufacturing" / "manifest.json").read_text())["models"]
    assert (models["counts"]["bundled"], models["counts"]["excluded"]) == (1, 1)
    assert verify(board_dir, "--sch", str(output / ROOT)) == 0


def test_a_stock_body_reached_by_an_absolute_path_or_another_variable_keeps_attribution(
    library, tmp_path
):
    body = library / "Resistor_SMD.3dshapes" / "R_0805_2012Metric.step"
    refs = {
        "absolute": str(body),
        "variable": "${MY_MODELS}/Resistor_SMD.3dshapes/R_0805_2012Metric.step",
    }
    for name, ref in refs.items():
        pcb = project(tmp_path, board(("U1", ref)), name=name)
        variables = {**model_variables(pcb), "MY_MODELS": str(library)}

        bundle = bundle_project_models(pcb.read_bytes(), pcb_path=pcb, variables=variables)

        assert bundle.origins == {
            f"{MODELS_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step": "kicad"
        }, name
        assert ATTRIBUTION_MEMBER in bundle.members, name
    # A body outside every library root stays "other".
    stray = tmp_path / "stray.step"
    stray.write_bytes(b"ISO-10303-21 stray")
    assert model_audit.model_source(str(stray), stray, None, None, [library]) == "other"


@pytest.mark.parametrize("ref", ["missing.step", "C2286.step"])
def test_readiness_publishes_a_ref_left_dangling_or_excluded_under_3dmodels(library, tmp_path, ref):
    board_dir = model_design(tmp_path, f"${{KIPRJMOD}}/3dmodels/{ref}", RESISTOR)
    output = board_dir / "output"
    if ref == "C2286.step":
        (output / "3dmodels").mkdir()
        (output / "3dmodels" / ref).write_bytes(LCSC_BODY)
    generate(board_dir, "--sch", str(output / ROOT))
    assert verify(board_dir, "--sch", str(output / ROOT)) == 0

    # A body the package says it bundled must still be there.
    options = options_for(board_dir, "--sch", str(output / ROOT))
    reseal(
        options,
        lambda shipped: shipped.pop("3dmodels/Resistor_SMD.3dshapes/R_0805_2012Metric.step"),
    )
    assert any(
        "absent from kicad_project.zip" in p
        for p in readiness_cmd._verify_project_provenance(options)
    )


def test_two_project_bodies_with_the_same_bytes_publish_and_ship_once(library, tmp_path):
    board_dir = model_design(tmp_path, "${KIPRJMOD}/3dmodels/a.step", "${KIPRJMOD}/3dmodels/b.step")
    output = board_dir / "output"
    (output / "3dmodels").mkdir()
    for name in ("a.step", "b.step"):
        (output / "3dmodels" / name).write_bytes(b"ISO-10303-21 same bytes")
    generate(board_dir, "--sch", str(output / ROOT))

    shipped = members(output / "manufacturing" / "kicad_project.zip")
    assert list(bodies_of(shipped)) == ["a.step"]
    assert verify(board_dir, "--sch", str(output / ROOT)) == 0


def test_readiness_does_not_ship_a_file_its_manifest_lists_as_excluded(library, tmp_path):
    board_dir = model_design(tmp_path, "${KIPRJMOD}/models/housing.obj", RESISTOR)
    output = board_dir / "output"
    (output / "models").mkdir()
    (output / "models" / "housing.obj").write_bytes(b"o housing")
    generate(board_dir, "--sch", str(output / ROOT))

    shipped = members(output / "manufacturing" / "kicad_project.zip")
    assert not [name for name in shipped if name.endswith(".obj")], list(shipped)
    models = json.loads((output / "manufacturing" / "manifest.json").read_text())["models"]
    assert (models["counts"]["bundled"], models["counts"]["excluded"]) == (1, 1)
    assert verify(board_dir, "--sch", str(output / ROOT)) == 0
