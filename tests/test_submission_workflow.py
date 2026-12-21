"""Offline tests for the submit-jlcpcb workflow; any network contact fails the test."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kicad_tools.export import submission_workflow as wf
from kicad_tools.parts.jlcpcb_api import ComponentInventory
from kicad_tools.validate import fab_dfm_parity as fdp
from tests.test_submission_plan import csv_bytes

PCB = (
    '(kicad_pcb\n  (layers\n    (0 "F.Cu" signal)\n    (1 "In1.Cu" signal)\n'
    '    (2 "In2.Cu" signal)\n    (31 "B.Cu" signal)\n    (44 "Edge.Cuts" user)\n  )\n)\n'
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Source:
    def __init__(self, stock):
        self.stock = stock
        self.calls = 0

    def get_component_inventory(self, codes):
        self.calls += 1
        rows = tuple(
            {"componentCode": c, "stockCount": self.stock[c]} for c in codes if c in self.stock
        )
        return ComponentInventory(rows, datetime.now(timezone.utc))


class Boom:
    def get_component_inventory(self, codes):
        pytest.fail("network contacted")


@pytest.fixture
def env(tmp_path):
    src = tmp_path / "src"
    bundle = src / "output" / "manufacturing"
    bundle.mkdir(parents=True)
    (src / "b.kicad_pcb").write_text(PCB)
    (src / "b.kicad_sch").write_text("(kicad_sch)\n")
    (bundle / "bom.csv").write_bytes(
        csv_bytes(
            ["Comment", "Designator", "Footprint", "LCSC Part #", "Quantity"],
            [["10k", "R1,R2", "R_0402", "C1", 2], ["1u", "C1", "C_0402", "C2", 1]],
        )
    )
    (bundle / "cpl.csv").write_bytes(
        csv_bytes(
            ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"],
            [
                ["R1", "10k", "R_0402", "1mm", "1mm", "0", "Top"],
                ["R2", "10k", "R_0402", "2mm", "1mm", "0", "Top"],
                ["C1", "1u", "C_0402", "3mm", "1mm", "0", "Top"],
            ],
        )
    )
    (bundle / "gerbers.zip").write_bytes(b"PK\x03\x04gerber")
    return {"bundle": bundle, "src": src, "out": tmp_path / "out"}


def write_manifest(env, signoff=True, board_sha=None, preflight=None):
    files = {
        p.name: {"sha256": sha(p.read_bytes()), "size": p.stat().st_size}
        for p in env["bundle"].iterdir()
        if p.name != "manifest.json"
    }
    tapeout = {
        "board_sha256": board_sha or sha((env["src"] / "b.kicad_pcb").read_bytes()),
        "readiness_sha256": "a" * 64,
    }
    if signoff:
        tapeout["human_signoff"] = {"reviewer": "Ann", "signed_at": "2026-11-01T00:00:00Z"}
    document = {"files": files, "tapeout": tapeout}
    if preflight is not None:
        document["preflight"] = preflight
    (env["bundle"] / "manifest.json").write_text(json.dumps(document))


def stock_check(parts):
    """A ``bom_lcsc_stock`` entry in the shape ``kct export`` records (Issue #11206)."""
    return {
        "name": "bom_lcsc_stock",
        "status": "OK",
        "message": "recorded",
        "data": {
            "order_boards": 1,
            "inventory_covered": [],
            "strict": False,
            "parts": parts,
            "unresolved": [],
        },
    }


def run(env, source=None, **kw):
    return wf.run_submission(
        bundle_root=env["bundle"],
        board=env["src"] / "b.kicad_pcb",
        schematic=env["src"] / "b.kicad_sch",
        quantity=kw.pop("quantity", 10),
        output_dir=env["out"],
        inventory_source=source,
        **kw,
    )


@pytest.mark.parametrize("fault", ["tamper", "nosignoff", "boardsha"])
def test_preflight_refusals_make_no_network_calls(env, fault):
    write_manifest(
        env, signoff=fault != "nosignoff", board_sha="0" * 64 if fault == "boardsha" else None
    )
    if fault == "tamper":
        (env["bundle"] / "bom.csv").write_bytes(b"changed")
    with pytest.raises(wf.WorkflowError):
        run(env, Boom(), dry_run=True)
    assert not (env["out"] / "handoff").exists()


def test_settings_come_from_board_and_cpl(env):
    write_manifest(env)
    facts = wf.preflight(env["bundle"], env["src"] / "b.kicad_pcb")
    assert facts.board_layers == 4
    assert facts.assembly_sides == ("top",)


def test_dry_run_passes_and_writes_review_page(env):
    write_manifest(env)
    source = Source({"C1": 100, "C2": 100})
    result = run(env, source, dry_run=True)
    assert not result.stock.blocked
    assert result.states == {
        "prepared": "prepared",
        "stock_check": "stock-checked",
        "upload": "not-performed",
    }
    index = (result.page.directory / "index.md").read_text()
    assert "## Stock check" in index and "ordered" not in index.lower().replace("order: not", "")
    plan = json.loads(result.plan.plan_bytes)
    assert plan["settings"]["board_layers"] == 4
    assert plan["board_quantity"] == 10


def test_short_and_unknown_stock_block_and_are_listed(env):
    write_manifest(env)
    result = run(env, Source({"C1": 5}), dry_run=True)  # C1 needs 20, C2 unreturned
    assert result.stock.blocked
    failures = wf.format_stock_failures(result.stock)
    assert any("C1: need 20, stock 5" in f for f in failures)
    assert any("C2: need 10, stock unknown" in f for f in failures)
    assert result.states["stock_check"] == "blocked"


def test_no_credentials_means_unknown_blocks(env):
    write_manifest(env)
    result = run(env, None, dry_run=True)
    assert result.stock.blocked
    assert {line.status for line in result.stock.lines} == {"unknown"}


def test_inventory_covered_line_is_acknowledged(env):
    write_manifest(env)
    result = run(env, Source({"C1": 100}), dry_run=True, inventory_covered=["C2"])
    assert not result.stock.blocked
    assert {line.catalog_id: line.status for line in result.stock.lines} == {
        "C1": "ok",
        "C2": "covered",
    }


def test_upload_refused_when_blocked_or_dry_run(env):
    write_manifest(env)
    with pytest.raises(wf.WorkflowError):
        run(env, Source({}), dry_run=True, upload=True, reviewer="A", credentials=object())
    with pytest.raises(wf.WorkflowError, match="Stock gate blocked"):
        run(env, Source({}), dry_run=False, upload=True, reviewer="A", credentials=object())


def test_upload_leg_records_receipt_via_mock_transport(env):
    from kicad_tools.manufacturers import jlc_upload

    write_manifest(env)
    creds = wf.JLCCredentials("app", "ak", "sk")
    result = run(
        env,
        Source({"C1": 100, "C2": 100}),
        dry_run=False,
        upload=True,
        reviewer="Ann",
        credentials=creds,
        transport=MockTransport(),
    )
    assert result.upload["state"] != "not-performed"
    assert result.upload["factory_receipt"] is False
    ledger = jlc_upload.UploadLedger.open(env["out"] / "upload-ledger.jsonl")
    assert len(ledger.attempts()) == 1
    assert "ordered" not in result.states.values()


class MockTransport:
    """Scripted protocol responses; never touches a socket."""

    def __init__(self):
        from kicad_tools.manufacturers import jlc_upload as ju

        self.identity = ju.TransportIdentity("fake-mock-protocol", False)
        self._responses = [
            ju.TransportResponse(
                200, {}, json.dumps({"code": 200, "success": True, "data": "key-1"}).encode()
            ),
            ju.TransportResponse(
                200,
                {},
                json.dumps({"code": 200, "success": True, "data": {"layers": 4}}).encode(),
            ),
        ]
        self.calls = 0

    def _next(self):
        self.calls += 1
        return self._responses.pop(0)

    def post_multipart(self, url, *, headers, fields, files):
        return self._next()

    def post_json(self, url, *, headers, body):
        return self._next()


def test_review_page_renders_site_handoff_without_order_state(env):
    from kicad_tools.export.submission_review import render_review_page

    write_manifest(env)
    result = run(env, Source({"C1": 100, "C2": 100}), dry_run=True)
    site = {
        "state": "in-cart",
        "driver_version": "jlc-site-driver-1",
        "cart_url": "https://cart.jlcpcb.com/x",
        "quote_total": "$42.10",
        "lead_time": "5 days",
        "uploaded_hashes": {"bom.csv": "ab" * 32},
        "steps": [{"name": "upload-bom", "screenshot": "01-upload-bom.png", "detail": {}}],
        "match_diff": [],
        "remaining_human_steps": ["Place and pay for the order yourself"],
    }
    with pytest.raises(Exception, match="fab-view sign-off"):
        render_review_page(result.plan, destination=env["out"] / "cart-refused", site=site)
    page = render_review_page(
        result.plan,
        destination=env["out"] / "cart-page",
        site=site,
        fab_review_signoff={"reviewer": "Ann"},
    )
    text = (page.directory / "index.md").read_text()
    assert "https://cart.jlcpcb.com/x" in text and "$42.10" in text and "5 days" in text
    assert "- cart: in-cart" in text and "- factory_matching: factory-matched" in text
    assert "order: ordered" not in text
    assert "- [ ] Place and pay for the order yourself" in text


# --- Issue #8537: sign-off producer, split preflight errors, stock export shape ---


def export_shaped_manifest(env):
    """Manifest as ``kct export`` writes it: files only, no ``tapeout`` block."""
    bundle = env["bundle"]
    files = {
        p.relative_to(bundle).as_posix(): {"sha256": sha(p.read_bytes()), "size": p.stat().st_size}
        for p in bundle.rglob("*")
        if p.is_file() and p.name != "manifest.json"
    }
    (bundle / "manifest.json").write_text(json.dumps({"version": "1.0", "files": files}))


GATES = ("kct_check", "native_drc", "artifacts", "bom")


def write_receipt(
    env,
    *,
    status="ready",
    board=None,
    gates=GATES,
    failed=(),
    cover=True,
    blockers=(),
    extra_inputs=(),
):
    """A ``kct readiness``-shaped receipt at ``<board>/output/readiness.json``.

    ``inputs`` are board-relative paths hashed from disk (board, bundle files,
    manifest.json, plus any ``extra_inputs`` paths).
    """
    bundle = env["bundle"]
    board_file = env["src"] / "b.kicad_pcb"
    src = env["src"]
    inputs = {"b.kicad_pcb": sha(board if board is not None else board_file.read_bytes())}
    if cover:
        for p in bundle.rglob("*"):
            if p.is_file():
                inputs[p.relative_to(src).as_posix()] = sha(p.read_bytes())
    for extra in extra_inputs:
        inputs[extra] = sha((src / extra).read_bytes())
    checks = [{"name": g, "status": "failed" if g in failed else "passed"} for g in gates]
    path = src / "output" / "readiness.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": status,
                "blockers": list(blockers),
                "checks": checks,
                "inputs": inputs,
            }
        )
    )
    return path


@pytest.fixture
def render_receipt(env):
    """Mirror a generated receipt that delegates render coverage to its manufacturing manifest."""
    from kicad_tools.cli.board_readiness import readiness_input_hash

    bundle = env["bundle"]
    renders = bundle / "renders"
    renders.mkdir()
    (renders / "pcb-front.svg").write_text("<svg/>")
    (renders / "assembly.csv").write_text("Ref,Part\nR1,example\n")
    export_shaped_manifest(env)
    manifest = bundle / "manifest.json"
    receipt = write_receipt(env)
    record = json.loads(receipt.read_bytes())
    del record["inputs"][(renders / "pcb-front.svg").relative_to(env["src"]).as_posix()]
    key = manifest.relative_to(env["src"]).as_posix()
    record["inputs"][key] = readiness_input_hash(key, manifest.read_bytes())
    receipt.write_text(json.dumps(record))
    return receipt


@pytest.mark.parametrize("canonical", [True, False], ids=["canonical", "legacy-raw"])
def test_signoff_binds_render_through_recorded_manifest(env, render_receipt, canonical):
    from kicad_tools.cli import main as kct

    bundle = env["bundle"]
    board = env["src"] / "b.kicad_pcb"
    manifest = bundle / "manifest.json"
    if not canonical:
        record = json.loads(render_receipt.read_bytes())
        record["inputs"][manifest.relative_to(env["src"]).as_posix()] = sha(manifest.read_bytes())
        render_receipt.write_text(json.dumps(record))

    args = [
        "tapeout-sign-off",
        str(bundle),
        "--board",
        str(board),
        "--readiness",
        str(render_receipt),
        "--reviewer",
        "unit test",
    ]
    assert kct(args) == 0
    tapeout = wf.preflight(bundle, board).manifest["tapeout"]
    assert tapeout["human_signoff"]["reviewer"] == "unit test"
    assert tapeout["readiness_sha256"] == sha(render_receipt.read_bytes())
    if canonical:
        assert kct(args) == 0


@pytest.mark.parametrize("missing", ["gerbers.zip", "bom.csv", "cpl.csv", "renders/assembly.csv"])
def test_signoff_still_requires_direct_fabrication_coverage(env, render_receipt, missing):
    bundle = env["bundle"]
    manifest = bundle / "manifest.json"
    original = manifest.read_bytes()
    record = json.loads(render_receipt.read_bytes())
    del record["inputs"][(bundle / missing).relative_to(env["src"]).as_posix()]
    render_receipt.write_text(json.dumps(record))

    with pytest.raises(wf.WorkflowError, match="does not cover bundle files"):
        wf.sign_off_bundle(
            bundle, env["src"] / "b.kicad_pcb", "unit test", readiness=render_receipt
        )
    assert manifest.read_bytes() == original


@pytest.mark.parametrize("condition", ["missing", "different-digest", "other-path"])
def test_indirect_render_coverage_requires_the_selected_manifest(env, render_receipt, condition):
    bundle = env["bundle"]
    manifest = bundle / "manifest.json"
    original = manifest.read_bytes()
    record = json.loads(render_receipt.read_bytes())
    key = manifest.relative_to(env["src"]).as_posix()
    del record["inputs"][key]
    if condition == "different-digest":
        record["inputs"][key] = sha(b"different revision")
    elif condition == "other-path":
        archive = env["src"] / "previous/manufacturing/manifest.json"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(original)
        record["inputs"][archive.relative_to(env["src"]).as_posix()] = sha(original)
    render_receipt.write_text(json.dumps(record))

    with pytest.raises(wf.WorkflowError, match="does not cover bundle files"):
        wf.sign_off_bundle(
            bundle, env["src"] / "b.kicad_pcb", "unit test", readiness=render_receipt
        )
    assert manifest.read_bytes() == original


@pytest.mark.parametrize("regenerate_manifest", [False, True])
def test_new_render_needs_a_matching_release_receipt(env, render_receipt, regenerate_manifest):
    bundle = env["bundle"]
    (bundle / "renders/pcb-front.svg").write_text("<svg>updated board</svg>")
    if regenerate_manifest:
        export_shaped_manifest(env)
    manifest = bundle / "manifest.json"
    original = manifest.read_bytes()

    with pytest.raises(wf.WorkflowError, match="sha256|does not cover bundle files"):
        wf.sign_off_bundle(
            bundle, env["src"] / "b.kicad_pcb", "unit test", readiness=render_receipt
        )
    assert manifest.read_bytes() == original


def test_export_bundle_plus_signoff_passes_preflight_and_dry_run(env):
    (env["bundle"] / "gerbers").mkdir()
    (env["bundle"] / "gerbers" / "gerbers.zip").write_bytes(b"PK\x03\x04gerber")
    (env["bundle"] / "gerbers.zip").unlink()
    (env["bundle"] / "kicad_project.zip").write_bytes(b"PK\x03\x04project")
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    with pytest.raises(wf.WorkflowError, match="human sign-off"):
        wf.preflight(env["bundle"], board)
    wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=write_receipt(env))
    facts = wf.preflight(env["bundle"], board)
    assert facts.artifacts["gerber"] == "gerbers/gerbers.zip"
    result = run(env, Source({"C1": 100, "C2": 100}), dry_run=True)
    assert not result.stock.blocked


def test_signoff_is_idempotent_and_updates_signed_at(env):
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    wf.sign_off_bundle(
        env["bundle"], board, "Ann", readiness=write_receipt(env), signed_at="2026-01-01T00:00:00Z"
    )
    rec = wf.sign_off_bundle(
        env["bundle"], board, "Bob", readiness=write_receipt(env), signed_at="2026-02-01T00:00:00Z"
    )
    gerber_sha = hashlib.sha256((env["bundle"] / "gerbers.zip").read_bytes()).hexdigest()
    assert rec["human_signoff"] == {
        "reviewer": "Bob",
        "signed_at": "2026-02-01T00:00:00Z",
        "gerber_sha256": gerber_sha,
    }
    wf.preflight(env["bundle"], board)


def _released(env):
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=write_receipt(env))
    return board


def test_fab_review_requires_release_signoff(env):
    export_shaped_manifest(env)
    with pytest.raises(wf.WorkflowError, match="release sign-off"):
        wf.sign_off_bundle(env["bundle"], env["src"] / "b.kicad_pcb", "Ann", stage="fab-review")


def test_release_only_preflights_without_fab_review(env):
    board = _released(env)
    assert wf.preflight(env["bundle"], board).fab_review_signoff is None


def test_fab_review_signoff_recorded_and_bound(env):
    board = _released(env)
    rec = wf.sign_off_bundle(env["bundle"], board, "Bob", stage="fab-review")
    assert rec["fab_review_signoff"]["reviewer"] == "Bob"
    assert rec["fab_review_signoff"]["gerber_sha256"] == rec["human_signoff"]["gerber_sha256"]
    assert wf.preflight(env["bundle"], board).fab_review_signoff["reviewer"] == "Bob"
    with pytest.raises(wf.WorkflowError, match="non-blank"):
        wf.sign_off_bundle(env["bundle"], board, " ", stage="fab-review")


def test_board_change_invalidates_both_signoffs(env):
    board = _released(env)
    wf.sign_off_bundle(env["bundle"], board, "Bob", stage="fab-review")
    board.write_text(board.read_text() + "\n; edited\n")
    with pytest.raises(wf.WorkflowError, match="Board file sha256"):
        wf.preflight(env["bundle"], board)


def test_gerber_change_invalidates_both_signoffs(env):
    board = _released(env)
    wf.sign_off_bundle(env["bundle"], board, "Bob", stage="fab-review")
    manifest_path = env["bundle"] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    # Re-hash the manifest record so only the sign-off binding can catch the change.
    (env["bundle"] / "gerbers.zip").write_bytes(b"PK\x03\x04other")
    manifest["files"]["gerbers.zip"] = {
        "sha256": hashlib.sha256(b"PK\x03\x04other").hexdigest(),
        "size": len(b"PK\x03\x04other"),
    }
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(wf.WorkflowError, match="gerber_sha256"):
        wf.preflight(env["bundle"], board)


def test_rerunning_release_signoff_drops_fab_review(env):
    board = _released(env)
    wf.sign_off_bundle(env["bundle"], board, "Bob", stage="fab-review")
    wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=write_receipt(env))
    assert wf.preflight(env["bundle"], board).fab_review_signoff is None


@pytest.mark.parametrize("reviewer", ["", "   "])
def test_signoff_refuses_blank_reviewer(env, reviewer):
    export_shaped_manifest(env)
    with pytest.raises(wf.WorkflowError, match="reviewer"):
        wf.sign_off_bundle(
            env["bundle"], env["src"] / "b.kicad_pcb", reviewer, readiness=write_receipt(env)
        )
    assert "tapeout" not in json.loads((env["bundle"] / "manifest.json").read_text())


def test_signoff_refuses_extra_or_missing_bundle_file(env):
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    (env["bundle"] / "extra.txt").write_text("x")
    with pytest.raises(wf.WorkflowError, match="extra.txt"):
        wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=write_receipt(env))
    (env["bundle"] / "extra.txt").unlink()
    (env["bundle"] / "cpl.csv").unlink()
    with pytest.raises(wf.WorkflowError, match="cpl.csv"):
        wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=write_receipt(env))


def test_board_changed_after_signoff_refuses(env):
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=write_receipt(env))
    board.write_text(PCB + "; edited\n")
    with pytest.raises(wf.WorkflowError, match="board_sha256"):
        wf.preflight(env["bundle"], board)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda m: m["files"].__setitem__("bom.csv", "oops"), "bom.csv is not an object"),
        (lambda m: m["files"]["bom.csv"].pop("size"), "bom.csv is missing required key 'size'"),
        (lambda m: m["files"]["bom.csv"].pop("sha256"), "bom.csv is missing required key 'sha256'"),
        (
            lambda m: m["files"]["bom.csv"].__setitem__("sha256", "0" * 64),
            "sha256 mismatch for bom.csv",
        ),
        (lambda m: m["files"]["bom.csv"].__setitem__("size", 1), "size mismatch for bom.csv"),
    ],
)
def test_preflight_distinct_record_errors(env, mutate, message):
    write_manifest(env)
    path = env["bundle"] / "manifest.json"
    manifest = json.loads(path.read_text())
    mutate(manifest)
    path.write_text(json.dumps(manifest))
    with pytest.raises(wf.WorkflowError) as err:
        wf.preflight(env["bundle"], env["src"] / "b.kicad_pcb")
    assert message.replace(" is not an object", "") in str(err.value) or message in str(err.value)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"status": "blocked"}, "not 'ready'"),
        ({"failed": ("native_drc",)}, "not passed"),
        ({"gates": ("kct_check", "bom")}, "missing"),
        ({"board": b"(kicad_pcb)\n"}, "stale: b.kicad_pcb"),
        ({"cover": False}, "does not cover bundle files"),
        ({"blockers": ["something open"]}, "has blockers"),
    ],
)
def test_signoff_refuses_bad_receipt_and_leaves_manifest_untouched(env, kwargs, message):
    export_shaped_manifest(env)
    manifest = (env["bundle"] / "manifest.json").read_bytes()
    receipt = write_receipt(env, **kwargs)
    with pytest.raises(wf.WorkflowError, match=message):
        wf.sign_off_bundle(env["bundle"], env["src"] / "b.kicad_pcb", "Ann", readiness=receipt)
    assert (env["bundle"] / "manifest.json").read_bytes() == manifest


def test_signoff_refuses_missing_receipt(env):
    export_shaped_manifest(env)
    with pytest.raises(wf.WorkflowError, match="receipt not found"):
        wf.sign_off_bundle(
            env["bundle"],
            env["src"] / "b.kicad_pcb",
            "Ann",
            readiness=env["src"] / "output" / "nope.json",
        )


def test_signoff_records_receipt_sha_and_preflight_requires_it(env):
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    receipt = write_receipt(env)
    rec = wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=receipt)
    assert rec["readiness_sha256"] == sha(receipt.read_bytes())
    path = env["bundle"] / "manifest.json"
    manifest = json.loads(path.read_text())
    del manifest["tapeout"]["readiness_sha256"]
    path.write_text(json.dumps(manifest))
    with pytest.raises(wf.WorkflowError, match="readiness receipt"):
        wf.preflight(env["bundle"], board)


@pytest.mark.parametrize("victim", ["b.kicad_sch", "rules.kicad_dru"])
def test_signoff_refuses_receipt_stale_for_design_inputs(env, victim):
    """A schematic/rules file edited after the receipt must refuse, manifest untouched."""
    (env["src"] / "rules.kicad_dru").write_text("(version 1)\n")
    (env["src"] / "b.kicad_sch").write_text("(kicad_sch)\n")
    export_shaped_manifest(env)
    receipt = write_receipt(env, extra_inputs=("b.kicad_sch", "rules.kicad_dru"))
    (env["src"] / victim).write_text("; edited after receipt\n")
    manifest = (env["bundle"] / "manifest.json").read_bytes()
    with pytest.raises(wf.WorkflowError, match=f"stale: {victim}"):
        wf.sign_off_bundle(env["bundle"], env["src"] / "b.kicad_pcb", "Ann", readiness=receipt)
    assert (env["bundle"] / "manifest.json").read_bytes() == manifest


def test_signoff_refuses_receipt_outside_board_output_dir(env):
    export_shaped_manifest(env)
    receipt = write_receipt(env)
    moved = env["src"] / "elsewhere.json"
    moved.write_bytes(receipt.read_bytes())
    with pytest.raises(wf.WorkflowError, match="output/readiness.json"):
        wf.sign_off_bundle(env["bundle"], env["src"] / "b.kicad_pcb", "Ann", readiness=moved)


def test_signoff_accepts_verify_receipt_location_and_relative_path(env, monkeypatch):
    """Issue #8592: `--verify`'s receipt location and a relative --readiness both work."""
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    receipt = write_receipt(env)
    verify_dir = env["src"] / "output" / "readiness-verification"
    verify_dir.mkdir()
    moved = verify_dir / "readiness.json"
    moved.write_bytes(receipt.read_bytes())
    receipt.unlink()
    monkeypatch.chdir(verify_dir)
    wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=Path("readiness.json"))
    wf.preflight(env["bundle"], board)


def test_signoff_refusal_names_both_receipt_locations(env):
    export_shaped_manifest(env)
    moved = env["src"] / "elsewhere" / "readiness.json"
    moved.parent.mkdir()
    moved.write_bytes(write_receipt(env).read_bytes())
    with pytest.raises(wf.WorkflowError, match="readiness-verification/readiness.json"):
        wf.sign_off_bundle(env["bundle"], env["src"] / "b.kicad_pcb", "Ann", readiness=moved)


def test_resigning_signed_bundle_still_succeeds_with_manifest_in_receipt(env):
    """The receipt hashes manifest.json (as kct readiness does); sign-off rewrites it."""
    export_shaped_manifest(env)
    board = env["src"] / "b.kicad_pcb"
    receipt = write_receipt(env)
    assert "output/manufacturing/manifest.json" in json.loads(receipt.read_text())["inputs"]
    wf.sign_off_bundle(env["bundle"], board, "Ann", readiness=receipt)
    wf.sign_off_bundle(env["bundle"], board, "Bob", readiness=receipt)
    wf.preflight(env["bundle"], board)


def test_signoff_refuses_receipt_for_a_different_board_file(env):
    export_shaped_manifest(env)
    receipt = write_receipt(env)
    other = env["src"] / "other.kicad_pcb"
    other.write_text(PCB + "; a different board\n")
    with pytest.raises(wf.WorkflowError, match="not produced for this --board"):
        wf.sign_off_bundle(env["bundle"], other, "Ann", readiness=receipt)


# --- fab-dfm attestation (issue #8841) ---------------------------------------


def _full(**over):
    """All 14 categories attested clean (0/0/N), with ``over`` replacing rows."""
    out = {c: {"danger": 0, "warning": 0, "good": 1} for c in wf.DFM_CATEGORY_RULES}
    out.update(over)
    return out


DFM = _full(
    silkscreen_to_pad={"danger": 3, "warning": 1, "good": 5},  # covered by silk_over_copper
    # covered by tht_smd_spacing; the default report holds none of its findings
    tht_to_smd={"danger": 5, "warning": 5, "good": 0},
)


def _kct(board, violations=None):
    sha = hashlib.sha256(Path(board).read_bytes()).hexdigest()
    v = (
        [{"rule_id": "silk_over_copper", "severity": "warning"}]
        if violations is None
        else violations
    )
    return {"pcb_sha256": sha, "violations": v}


def _dfm(env, board, counts=DFM, report=None, reviewer="Bob"):
    return wf.sign_off_bundle(
        env["bundle"],
        board,
        reviewer,
        stage="fab-dfm",
        dfm_counts=counts,
        kct_report=_kct(board) if report is None else report,
    )


def test_fab_dfm_records_counts_and_lists_uncovered_mismatch(env):
    board = _released(env)
    receipt = env["src"] / "output" / "readiness.json"
    before = receipt.read_bytes()
    rec = _dfm(env, board)["fab_dfm"]
    assert rec["counts"] == DFM
    assert rec["kct_counts"] == {"silk_over_copper": 1}
    assert rec["kct_by_category"]["silkscreen_to_pad"] == 1
    assert rec["kct_by_category"]["tht_to_smd"] == 0
    assert [m["category"] for m in rec["mismatches"]] == ["tht_to_smd"]
    assert rec["mismatches"][0] == {
        "category": "tht_to_smd",
        "fab_danger": 5,
        "kct_rules": ["tht_smd_spacing"],
        "kct": 0,
    }
    assert rec["gerber_sha256"] and rec["board_sha256"]
    assert rec["kct_report_pcb_sha256"] == rec["board_sha256"]
    assert rec["source"] == "JLCDFM, manual attestation"
    assert receipt.read_bytes() == before
    assert wf.preflight(env["bundle"], board).fab_dfm["reviewer"] == "Bob"


def test_fab_dfm_covered_category_with_zero_kct_is_mismatch(env):
    board = _released(env)
    rec = _dfm(env, board, report=_kct(board, []))["fab_dfm"]
    assert {m["category"] for m in rec["mismatches"]} == {"silkscreen_to_pad", "tht_to_smd"}


_ROW = {"danger": 1, "warning": 0, "good": 0}


@pytest.mark.parametrize(
    "counts",
    [
        _full(nope=_ROW),
        _full(tht_to_smd={"danger": -1, "warning": 0, "good": 0}),
        _full(tht_to_smd={"danger": 1.5, "warning": 0, "good": 0}),
        _full(tht_to_smd={"danger": True, "warning": 0, "good": 0}),
        _full(tht_to_smd={"bad": 1, "danger": 0, "warning": 0, "good": 0}),
        _full(trace_spacing={}),  # no levels: never zero-filled
        _full(trace_spacing={"warning": 4}),  # danger/good omitted
        {"fiducial": {"danger": 0, "warning": 0, "good": 2}},  # 1 of 14 categories
        {},
    ],
)
def test_fab_dfm_invalid_input_refused_and_manifest_untouched(env, counts):
    board = _released(env)
    before = (env["bundle"] / "manifest.json").read_bytes()
    with pytest.raises(wf.WorkflowError):
        _dfm(env, board, counts=counts)
    assert (env["bundle"] / "manifest.json").read_bytes() == before


def test_fab_dfm_partial_categories_name_the_missing_ones(env):
    board = _released(env)
    with pytest.raises(wf.WorkflowError, match="missing: .*trace_spacing"):
        _dfm(env, board, counts={"fiducial": _ROW})


def test_fab_dfm_refuses_kct_report_for_another_board(env):
    board = _released(env)
    before = (env["bundle"] / "manifest.json").read_bytes()
    other = _kct(board)
    other["pcb_sha256"] = "0" * 64
    for bad in (other, {"violations": []}):  # wrong board; no pcb_sha256 at all
        with pytest.raises(wf.WorkflowError, match="not for this --board"):
            _dfm(env, board, report=bad)
    assert (env["bundle"] / "manifest.json").read_bytes() == before


def _scope_record(**flags):
    """The ``scope`` block ``kct check --bbox/--refs/--nets --output`` writes (#8016)."""
    from kicad_tools.validate.scope import CheckScope

    return CheckScope.from_args(**flags).to_dict(findings_total=1, findings_in_scope=0)


@pytest.mark.parametrize(
    "scope",
    [
        _scope_record(bbox="16,16,17,17"),
        _scope_record(refs="R1"),
        _scope_record(nets="GND"),
        # The record's presence refuses, not its flag: the findings are already gone.
        {**_scope_record(bbox="16,16,17,17"), "signoff_eligible": True},
        {},
    ],
    ids=["bbox", "refs", "nets", "edited-eligible", "empty"],
)
def test_fab_dfm_refuses_scoped_kct_report_and_keeps_recorded_comparison(env, scope):
    """Issue #11788: a scoped report dropped findings; it cannot stand for the whole board."""
    board = _released(env)
    recorded = _dfm(env, board)["fab_dfm"]  # whole-board: kct covers silkscreen_to_pad
    assert [m["category"] for m in recorded["mismatches"]] == ["tht_to_smd"]
    path = env["bundle"] / "manifest.json"
    before = path.read_bytes()
    # Same board sha; the scope filtered out the one silk_over_copper finding.
    scoped = {**_kct(board, []), "scope": scope}
    with pytest.raises(wf.WorkflowError, match="whole-board"):
        _dfm(env, board, report=scoped)
    assert path.read_bytes() == before


def test_fab_dfm_accepts_unscoped_report_with_or_without_scope_field(env):
    """A report that predates the optional ``scope`` field (#8016) is whole-board."""
    board = _released(env)
    legacy = _kct(board)
    assert "scope" not in legacy
    for report in (legacy, {**legacy, "scope": None}):
        rec = _dfm(env, board, report=report)["fab_dfm"]
        assert rec["kct_counts"] == {"silk_over_copper": 1}
        assert [m["category"] for m in rec["mismatches"]] == ["tht_to_smd"]


def test_fab_dfm_invalidated_by_gerber_change(env):
    board = _released(env)
    _dfm(env, board)
    m = json.loads((env["bundle"] / "manifest.json").read_text())
    m["tapeout"]["fab_dfm"]["gerber_sha256"] = "1" * 64
    (env["bundle"] / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(wf.WorkflowError):
        wf.preflight(env["bundle"], board)


@pytest.mark.parametrize(
    "breakage",
    [
        "counts_str",
        "row_str",
        "mismatch_missing_key",
        "no_mismatches",
        "by_category_str",
        "by_category_count",
    ],
)
def test_fab_dfm_hand_edited_record_is_clean_error(env, breakage):
    board = _released(env)
    _dfm(env, board)
    path = env["bundle"] / "manifest.json"
    m = json.loads(path.read_text())
    rec = m["tapeout"]["fab_dfm"]
    if breakage == "counts_str":
        rec["counts"] = "x"
    elif breakage == "row_str":
        rec["counts"]["fiducial"] = "x"
    elif breakage == "mismatch_missing_key":
        rec["mismatches"] = [{"fab_danger": 1}]
    elif breakage == "by_category_str":
        rec["kct_by_category"] = "x"
    elif breakage == "by_category_count":
        rec["kct_by_category"] = {"fiducial": "x"}
    else:
        del rec["mismatches"]
    path.write_text(json.dumps(m))
    with pytest.raises(wf.WorkflowError, match="Malformed tapeout.fab_dfm"):
        wf.preflight(env["bundle"], board)


def test_fab_dfm_requires_release_signoff(env):
    export_shaped_manifest(env)
    with pytest.raises(wf.WorkflowError, match="release sign-off"):
        _dfm(env, env["src"] / "b.kicad_pcb")


def test_fab_dfm_invalidated_by_board_change(env):
    board = _released(env)
    _dfm(env, board)
    board.write_bytes(board.read_bytes() + b"\n; changed")
    with pytest.raises(wf.WorkflowError):
        wf.preflight(env["bundle"], board)


def test_fab_dfm_not_required_by_fab_review(env):
    board = _released(env)
    wf.sign_off_bundle(env["bundle"], board, "Bob", stage="fab-review")
    assert wf.preflight(env["bundle"], board).fab_dfm is None


# --- Issue #11777: saved findings are attributed by the checker's parity table --

BOARD02_REPORT = (
    Path(__file__).resolve().parents[1]
    / "boards/02-charlieplex-led/output/readiness-attempt/kct-check.json"
)

#: The five ``tht_smd_spacing`` warnings saved in the committed Board 02 report.
BOARD02_THT = [
    {
        "rule_id": "tht_smd_spacing",
        "severity": "warning",
        "status": "warning",
        "waived": False,
        "fab_band": None,
        "corner_class": None,
        "message": f"THT/via to SMD pad ({pair})",
    }
    for pair in ("J1.1 to C2.1", "J1.1 to C2.2", "U1.1 to R5.2", "U1.8 to C1.1", "J2.5 to FID2.#0")
]


def test_fab_dfm_category_rules_are_the_checker_attribution():
    """The sign-off reads the parity table's ``count_rule_ids``, never a second copy."""
    rows = {r.category: r for r in fdp.PARITY_TABLE}
    assert len(wf.DFM_CATEGORY_RULES) == 14
    for cat, keys in wf.DFM_CATEGORY_RULES.items():
        assert keys == rows[cat].count_rule_ids, cat
        assert keys, f"{cat}: attested, yet no finding could be attributed to it"


def test_fab_dfm_board02_saved_tht_findings_clear_the_mismatch(env):
    """With the five saved findings kct counts 5; removed, the category is a mismatch."""
    board = _released(env)
    rec = _dfm(env, board, report=_kct(board, BOARD02_THT))["fab_dfm"]
    assert rec["kct_counts"] == {"tht_smd_spacing": 5}
    assert rec["kct_by_category"]["tht_to_smd"] == 5
    assert [m["category"] for m in rec["mismatches"]] == ["silkscreen_to_pad"]
    rec = _dfm(env, board, report=_kct(board, []))["fab_dfm"]
    assert rec["kct_by_category"]["tht_to_smd"] == 0
    assert {m["category"] for m in rec["mismatches"]} == {"silkscreen_to_pad", "tht_to_smd"}
    (tht,) = [m for m in rec["mismatches"] if m["category"] == "tht_to_smd"]
    assert tht["kct_rules"] == ["tht_smd_spacing"]


def test_fab_dfm_replays_the_committed_board02_report():
    """The committed report and its recorded board hash through the counting functions."""
    report = json.loads(BOARD02_REPORT.read_text())
    counts = _full(tht_to_smd=_ROW)

    def tht(violations):
        rep = {**report, "violations": violations}
        by_category = wf.kct_category_counts(rep, report["pcb_sha256"])
        mismatches = [m["category"] for m in wf.dfm_mismatches(counts, by_category)]
        return by_category["tht_to_smd"], mismatches

    saved = [v for v in report["violations"] if v.get("rule_id") == "tht_smd_spacing"]
    assert len(saved) == 5, "the committed Board 02 report this replay pins has changed"
    assert tht(report["violations"]) == (5, [])
    assert tht([v for v in report["violations"] if v not in saved]) == (0, ["tht_to_smd"])


@pytest.mark.parametrize("band", ["trace", "pad"])
def test_fab_dfm_band_finding_clears_only_its_own_spacing_category(env, band):
    """A ``physical_copper_gap`` finding is graded against one fab band (#8972)."""
    board = _released(env)
    own = f"{band}_spacing"
    other = "pad_spacing" if band == "trace" else "trace_spacing"
    report = _kct(
        board, [{"rule_id": "physical_copper_gap", "severity": "error", "fab_band": band}]
    )
    rec = _dfm(env, board, counts=_full(**{own: _ROW, other: _ROW}), report=report)["fab_dfm"]
    assert rec["kct_counts"] == {"physical_copper_gap": 1}
    assert rec["kct_by_category"][own] == 1
    assert rec["kct_by_category"][other] == 0
    assert [m["category"] for m in rec["mismatches"]] == [other]
    assert rec["mismatches"][0]["kct_rules"] == list(wf.DFM_CATEGORY_RULES[other])


def test_fab_dfm_bend_counts_to_sharp_corner_and_junction_does_not(env):
    """``#bend`` is the fab's category; ``#junction`` is kct-only over-reporting (#9037)."""
    board = _released(env)
    counts = _full(sharp_trace_corner=_ROW)

    def corner(corner_class):
        return _kct(
            board,
            [
                {
                    "rule_id": "sharp_trace_corner",
                    "severity": "warning",
                    "corner_class": corner_class,
                }
            ],
        )

    rec = _dfm(env, board, counts=counts, report=corner("bend"))["fab_dfm"]
    assert rec["kct_by_category"]["sharp_trace_corner"] == 1
    assert rec["mismatches"] == []
    rec = _dfm(env, board, counts=counts, report=corner("junction"))["fab_dfm"]
    assert rec["kct_counts"] == {"sharp_trace_corner": 1}
    assert rec["kct_by_category"]["sharp_trace_corner"] == 0
    assert [m["category"] for m in rec["mismatches"]] == ["sharp_trace_corner"]


@pytest.mark.parametrize("severity", ["error", "warning", "info"])
def test_fab_dfm_counts_attributed_findings_at_every_severity(env, severity):
    board = _released(env)
    report = _kct(board, [{"rule_id": "tht_smd_spacing", "severity": severity}])
    rec = _dfm(env, board, report=report)["fab_dfm"]
    assert rec["kct_by_category"]["tht_to_smd"] == 1
    assert "tht_to_smd" not in {m["category"] for m in rec["mismatches"]}


def test_fab_dfm_unattributed_findings_clear_no_category(env):
    """A finding no attested category claims stays in the raw totals only."""
    board = _released(env)
    report = _kct(board, [{"rule_id": "silk_edge_clearance", "severity": "warning"}])
    rec = _dfm(env, board, report=report)["fab_dfm"]
    assert rec["kct_counts"] == {"silk_edge_clearance": 1}
    assert set(rec["kct_by_category"].values()) == {0}
    assert {m["category"] for m in rec["mismatches"]} == {"silkscreen_to_pad", "tht_to_smd"}


def test_fab_dfm_record_from_an_earlier_kct_still_preflights(env):
    """A manifest written before the per-category counts carry none; still readable."""
    board = _released(env)
    _dfm(env, board)
    path = env["bundle"] / "manifest.json"
    m = json.loads(path.read_text())
    rec = m["tapeout"]["fab_dfm"]
    del rec["kct_by_category"]
    rec["mismatches"][0]["kct_rules"] = []
    path.write_text(json.dumps(m))
    assert "kct_by_category" not in wf.preflight(env["bundle"], board).fab_dfm


# --- Issue #10431: the supplementary purchasing list, export through review page ---


class AskingSource(Source):
    """A stock source that records which catalog ids it is asked about."""

    def __init__(self, stock):
        super().__init__(stock)
        self.asked = []

    def get_component_inventory(self, codes):
        self.asked.append(list(codes))
        return super().get_component_inventory(codes)


def test_purchasing_list_flows_from_export_to_the_review_page(env, tmp_path, monkeypatch):
    from kicad_tools.export import assembly
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig
    from tests.test_manufacturing_package import FUSE_PURCHASING, _fuse_assembly_export

    src, bundle = env["src"], env["bundle"]
    for name in ("bom.csv", "cpl.csv"):
        (bundle / name).unlink()
    spec = src / "project.kct"
    monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)

    def export(rows):
        spec.write_text("kct_version: '1.0'\nproject:\n  name: Fuse bench controller\n" + rows)
        result = ManufacturingPackage(
            pcb_path=src / "b.kicad_pcb",
            schematic_path=src / "b.kicad_sch",
            manufacturer="jlcpcb",
            config=ManufacturingConfig(
                output_dir=bundle,
                include_project_zip=False,
                include_report=False,
                include_gerbers=False,
                silk_fix=False,
                emit_drc_constraints=False,
                auto_lcsc=False,
                preflight=PreflightConfig(skip_all=True),
            ),
        ).export()
        assert result.success, result.errors
        write_manifest(env)

    def submit(label, quantity):
        env["out"] = tmp_path / f"out-{label}-{quantity}"
        source = AskingSource({"C7000001": 500, "C7000002": 500})
        result = run(env, source, quantity=quantity, dry_run=True)
        assert not result.stock.blocked
        return source, result

    export(FUSE_PURCHASING)
    # The list is frozen with the bundle: edit it after the export and the
    # handoff refuses it, as it would an edited BOM or Gerber.
    frozen = (bundle / "purchasing.json").read_bytes()
    (bundle / "purchasing.json").write_bytes(frozen.replace(b"SYN-COVER-1", b"SYN-COVER-9"))
    with pytest.raises(wf.WorkflowError, match="purchasing.json"):
        submit("edited", 2)
    assert not (tmp_path / "out-edited-2").exists()
    (bundle / "purchasing.json").write_bytes(frozen)

    source, two = submit("pending", 2)
    _, one = submit("pending", 1)
    section = (two.page.directory / "index.md").read_text().split("## Purchasing list", 1)[1]

    assert "| Snap-on cover for the 5 x 20 mm fuse holder | 3 | 6 | F1, F2, F3 |" in section
    assert "| 5 x 20 mm cartridge, AC | 1 | 2 | F1 |" in section
    assert "- 5 x 20 mm cartridge, DC: 4 for this build (2 per board), linked F2, F3" in section
    assert (
        "| Snap-on cover for the 5 x 20 mm fuse holder | 3 | 3 |"
        in (one.page.directory / "index.md").read_text()
    )
    assert json.loads((two.page.directory / "purchasing.json").read_bytes())["items"][2] == {
        "description": "5 x 20 mm cartridge, DC",
        "per_board": 2,
        "required": 4,
        "refs": ["F2", "F3"],
        "status": "pending",
        "pending": "DC rating and breaking capacity still to be chosen",
    }
    # The fabricator side never learns of a supplementary row.
    assert source.asked == [["C7000001", "C7000002"]]
    plan = json.loads(two.plan.plan_bytes)
    assert [row["catalog_id"] for row in plan["demand"]] == ["C7000001", "C7000002"]
    matches = json.loads((two.plan.directory / "expected-matches.json").read_bytes())
    assert [match["reference"] for match in matches] == ["F1", "F2", "F3", "J2"]

    export(
        FUSE_PURCHASING.replace(
            "    pending: DC rating and breaking capacity still to be chosen\n",
            "    manufacturer: Example Fuse Co\n    mpn: SYN-CART-DC\n",
        )
    )
    _, resolved = submit("resolved", 2)
    section = (resolved.page.directory / "index.md").read_text().split("## Purchasing list", 1)[1]

    assert "Outstanding selections: none" in section and "PENDING" not in section
    assert "| 5 x 20 mm cartridge, DC | 2 | 4 | F2, F3 | Example Fuse Co SYN-CART-DC |" in section


def test_terminal_map_flows_from_the_project_to_the_review_page(env, tmp_path, monkeypatch):
    """A declared terminal map reaches the assembler's page from a real export (Issue #10514).

    A terminal edited after the export is refused even when the bundle manifest
    agrees with the edited bytes, and the board quantity scales only the
    purchase.
    """
    from kicad_tools.export import assembly
    from kicad_tools.export import submission_plan as sp
    from kicad_tools.export.manufacturing import ManufacturingConfig, ManufacturingPackage
    from kicad_tools.export.preflight import PreflightConfig
    from tests.test_manufacturing_package import (
        SWITCH_ITEM,
        SWITCH_LAND,
        SWITCH_MAP,
        SWITCH_ROW,
        _fuse_assembly_export,
    )
    from tests.test_submission_review import switch_associations

    src, bundle = env["src"], env["bundle"]
    for name in ("bom.csv", "cpl.csv"):
        (bundle / name).unlink()
    (src / "b.kicad_pcb").write_text(SWITCH_LAND)
    (src / "project.kct").write_text(
        "kct_version: '1.0'\nproject:\n  name: Fuse bench controller\n"
        "purchasing:\n" + SWITCH_ROW + SWITCH_MAP
    )
    monkeypatch.setattr(assembly.AssemblyPackage, "export", _fuse_assembly_export)
    exported = ManufacturingPackage(
        pcb_path=src / "b.kicad_pcb",
        schematic_path=src / "b.kicad_sch",
        manufacturer="jlcpcb",
        config=ManufacturingConfig(
            output_dir=bundle,
            include_project_zip=False,
            include_report=False,
            include_gerbers=False,
            silk_fix=False,
            emit_drc_constraints=False,
            auto_lcsc=False,
            preflight=PreflightConfig(skip_all=True),
        ),
    ).export()
    assert exported.success, exported.errors
    write_manifest(env)
    frozen = (bundle / "purchasing.json").read_bytes()
    assert json.loads(frozen)["items"] == [SWITCH_ITEM]

    def submit(label):
        env["out"] = tmp_path / f"out-{label}"
        result = run(env, AskingSource({"C7000001": 500, "C7000002": 500}), quantity=2)
        assert not result.stock.blocked
        return result

    (bundle / "purchasing.json").write_bytes(frozen.replace(b'"terminal": "3"', b'"terminal": "4"'))
    write_manifest(env)
    with pytest.raises(sp.SubmissionError, match="exported contents"):
        submit("edited")
    assert not (tmp_path / "out-edited" / "handoff").exists()
    (bundle / "purchasing.json").write_bytes(frozen)
    write_manifest(env)

    reviewed = submit("reviewed")
    section = (reviewed.page.directory / "index.md").read_text().split("## Purchasing list", 1)[1]
    for association in switch_associations():
        assert association in section
    scaled = [SWITCH_ITEM | {"required": 2}]
    assert json.loads((reviewed.page.directory / "purchasing.json").read_bytes())["items"] == scaled
    assert json.loads(reviewed.plan.plan_bytes)["purchasing"]["items"] == scaled

    # A manifest-listed map without the export checksum is the buyer's own
    # claim, never the exporter's PCB check: refuse it before any handoff.
    unmarked = json.loads(frozen)
    unmarked.pop("kct_export_sha256")
    (bundle / "purchasing.json").write_text(json.dumps(unmarked, indent=2) + "\n")
    write_manifest(env)
    with pytest.raises(sp.SubmissionError, match="requires the export checksum"):
        submit("unmarked")
    assert not (tmp_path / "out-unmarked" / "handoff").exists()


# --- Issue #11236: the stock gate honors recorded catalog order minimums ----------


def test_stock_gate_applies_the_recorded_catalog_minimum(env):
    # Issue #11206's example shape: C1 fitted 2, stock 2, catalog minimum 4, one board.
    write_manifest(env, preflight=[stock_check([{"lcsc": "C1", "min_order": 4}])])
    result = run(env, Source({"C1": 2, "C2": 100}), quantity=1, dry_run=True)
    assert result.stock.blocked
    line = next(line for line in result.stock.lines if line.catalog_id == "C1")
    assert (line.need, line.stock, line.status) == (4, 2, "short")
    assert wf.format_stock_failures(result.stock) == [
        "C1: need 4, stock 2 (short): catalog minimum 4, 2 fitted"
    ]
    assert result.states["stock_check"] == "blocked"
    assert "- C1: need 4, stock 2, short" in (result.page.directory / "index.md").read_text()
    # ``required`` stays the fitted demand on the plan and on the snapshot.
    demand = json.loads(result.plan.plan_bytes)["demand"]
    assert demand[0] == {"catalog_id": "C1", "per_board": 2, "required": 2, "min_order": 4}
    snapshot = json.loads((env["out"] / "inventory-snapshot.json").read_bytes())
    assert snapshot["demand"] == demand


def test_catalog_minimum_below_fitted_demand_changes_nothing(env):
    write_manifest(
        env,
        preflight=[stock_check([{"lcsc": "C1", "min_order": 4}, {"lcsc": "C2", "min_order": 30}])],
    )
    result = run(env, Source({"C1": 100, "C2": 29}), dry_run=True)  # quantity 10
    lines = {line.catalog_id: line for line in result.stock.lines}
    assert (lines["C1"].need, lines["C1"].status, lines["C1"].reason) == (20, "ok", "")
    assert (lines["C2"].need, lines["C2"].stock, lines["C2"].status) == (30, 29, "short")
    assert wf.format_stock_failures(result.stock) == [
        "C2: need 30, stock 29 (short): catalog minimum 30, 10 fitted"
    ]


def test_inventory_covered_stays_covered_above_the_catalog_minimum(env):
    write_manifest(env, preflight=[stock_check([{"lcsc": "C1", "min_order": 4}])])
    result = run(
        env, Source({"C1": 2, "C2": 100}), quantity=1, dry_run=True, inventory_covered=["C1"]
    )
    assert not result.stock.blocked
    assert {line.catalog_id: line.status for line in result.stock.lines} == {
        "C1": "covered",
        "C2": "ok",
    }


def test_bundle_without_a_recorded_stock_check_gates_on_fitted_demand(env):
    write_manifest(env)
    result = run(env, Source({"C1": 2, "C2": 100}), quantity=1, dry_run=True)
    assert not result.stock.blocked
    assert {line.catalog_id: line.need for line in result.stock.lines} == {"C1": 2, "C2": 1}
    assert all(item["min_order"] is None for item in json.loads(result.plan.plan_bytes)["demand"])


def older_plan(env, preflight=None):
    """A handoff as the code before Issue #11236 froze it, reopened at its digest.

    Its demand rows carry no ``min_order`` key at all, and it is reloaded through
    ``verify_submission`` with only the published directory and the retained
    digest, the way an operator resumes an existing handoff.
    """
    from kicad_tools.export import submission_plan as sp
    from tests.test_submission_plan import republish

    write_manifest(env, preflight=preflight)
    plan = run(env, Source({"C1": 100, "C2": 100}), quantity=1, dry_run=True).plan

    def strip(core):
        for item in core["demand"]:
            del item["min_order"]

    published = republish(plan, strip, env["out"] / "older")
    reopened = sp.verify_submission(published.directory, published.sha256)
    assert [sorted(item) for item in json.loads(reopened.plan_bytes)["demand"]] == [
        ["catalog_id", "per_board", "required"]
    ] * 2
    return reopened, plan


def gate_older_plan(env, reopened, plan, stock):
    return wf.stock_gate(
        reopened,
        source=Source({"C1": stock, "C2": 100}),
        snapshot_path=env["out"] / f"older-snapshot-{stock}.json",
        observed_at="2026-01-01T00:00:00Z",
        bundle_root=plan.bundle_root,
        source_root=plan.source_root,
    )


@pytest.mark.parametrize(("stock", "status"), [(2, "short"), (3, "short"), (4, "ok")])
def test_older_plan_takes_the_minimum_from_its_bound_manifest(env, stock, status):
    # The frozen manifest records a catalog minimum of 4 for C1 (fitted 2, one
    # board).  The older plan's rows do not repeat it, but the plan is hash-bound
    # to that manifest, so the gate must not pass on stock 2 or 3.
    reopened, plan = older_plan(env, preflight=[stock_check([{"lcsc": "C1", "min_order": 4}])])
    report = gate_older_plan(env, reopened, plan, stock)
    line = next(line for line in report.lines if line.catalog_id == "C1")
    assert (line.need, line.stock, line.status) == (4, stock, status)
    assert report.blocked == (status == "short")
    if status == "short":
        assert wf.format_stock_failures(report) == [
            f"C1: need 4, stock {stock} (short): catalog minimum 4, 2 fitted"
        ]
    # Same verdict as a plan prepared now from the same bundle.
    fresh = wf.stock_gate(
        plan,
        source=Source({"C1": stock, "C2": 100}),
        snapshot_path=env["out"] / "fresh-snapshot.json",
        observed_at="2026-01-01T00:00:00Z",
    )
    assert [line.as_dict() for line in report.lines] == [line.as_dict() for line in fresh.lines]
    # The older handoff is unchanged: same digest, snapshot rows without the field.
    snapshot = json.loads((env["out"] / f"older-snapshot-{stock}.json").read_bytes())
    assert snapshot["plan_sha256"] == reopened.sha256
    assert all("min_order" not in item for item in snapshot["demand"])


def test_older_plan_from_a_bundle_without_a_minimum_record_gates_on_fitted_demand(env):
    reopened, plan = older_plan(env)
    report = gate_older_plan(env, reopened, plan, 2)
    assert {line.catalog_id: (line.need, line.status) for line in report.lines} == {
        "C1": (2, "ok"),
        "C2": (1, "ok"),
    }


def test_older_plan_inventory_covered_stays_covered(env):
    reopened, plan = older_plan(env, preflight=[stock_check([{"lcsc": "C1", "min_order": 4}])])
    report = wf.stock_gate(
        reopened,
        source=Source({"C1": 2, "C2": 100}),
        snapshot_path=env["out"] / "older-covered.json",
        observed_at="2026-01-01T00:00:00Z",
        inventory_covered=["C1"],
        bundle_root=plan.bundle_root,
        source_root=plan.source_root,
    )
    assert not report.blocked
    assert {line.catalog_id: line.status for line in report.lines} == {"C1": "covered", "C2": "ok"}


@pytest.mark.parametrize(
    ("boards", "minimum", "stock"),
    [
        (1, 4, 2),  # Issue #11206's example: the minimum sets the order size
        (1, 4, 4),
        (3, 4, 6),  # fitted demand (6) is at or above the minimum
        (3, 4, 5),
        (2, 10, 4),
        (1, None, 2),  # a record from before #11206 carries no minimum
    ],
)
def test_stock_gate_agrees_with_the_readiness_stock_evaluator(env, boards, minimum, stock):
    from kicad_tools.export.preflight import evaluate_lcsc_stock

    def record(code, refs, per_board, minimum, stock):
        row = {"lcsc": code, "refs": refs, "per_board": per_board, "stock": stock, "verified": True}
        if minimum is not None:
            row["min_order"] = minimum
        return row

    entry = stock_check(
        [record("C1", ["R1", "R2"], 2, minimum, stock), record("C2", ["C1"], 1, 1, 100)]
    )
    write_manifest(env, preflight=[entry])
    readiness = evaluate_lcsc_stock(entry["data"], boards, frozenset(), False)
    result = run(env, Source({"C1": stock, "C2": 100}), quantity=boards, dry_run=True)
    line = next(line for line in result.stock.lines if line.catalog_id == "C1")
    assert ("-> C1:" in readiness.details) == (line.status == "short")
    assert ("-> C2:" in readiness.details) is False
    assert result.stock.blocked == (line.status == "short")
