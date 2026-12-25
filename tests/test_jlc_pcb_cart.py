"""Frozen PCB identity through the public CLI. All page operations are synthetic."""

import builtins
import hashlib
import json
import shutil
import socket
from dataclasses import asdict
from pathlib import Path

import pytest

from kicad_tools import cli
from kicad_tools.export import submission_workflow as workflow
from kicad_tools.manufacturers import jlc_ledger
from kicad_tools.manufacturers import jlc_payment as payment
from kicad_tools.manufacturers import jlc_site_driver as driver
from kicad_tools.manufacturers.jlc_pcb_cart import PcbCartBinding, pcb_gerber_upload
from kicad_tools.parts import jlc_env
from tests import test_jlc_payment as checkout
from tests import test_jlc_site_driver as form
from tests.test_submission_workflow import _released, env  # noqa: F401
from tests.test_submit_jlcpcb_cli import _argv, _stock


class PcbOrderPage(checkout.FakeCheckoutPage):
    """The cart echoes the filename actually uploaded and quantity actually selected."""

    def __init__(self, scenario):
        state = checkout._state()
        order = json.loads(form.FIXTURE.read_text())
        state["url"] = order["url"]
        state["elements"].update(order["elements"])
        super().__init__(state)
        self.scenario = scenario
        self.gerber_name = ""
        self.gerber_digest = ""
        self.snapshots = 0

    def count(self, selector):
        element = self.state["elements"].get(selector)
        return 0 if element is None else element.get("count", 1)

    def fill(self, selector, value):
        if selector == form.S["pcba_quantity"]:
            self.state["elements"][selector]["value"] = value
        else:
            super().fill(selector, value)

    def select(self, selector, value):
        self.state["elements"][selector]["value"] = value

    def set_file(self, selector, path):
        if selector == form.S["gerber_input"]:
            self.gerber_name = path.name
            self.gerber_digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def click(self, selector):
        assert selector != checkout.S["pay_button"], "these rehearsals cannot pay"
        super().click(selector)
        if selector == form.S["save_to_cart"]:
            self.url = checkout.CART

    def pcb_cart_rows(self, selector):
        assert selector == checkout.S["cart_items"]
        self.snapshots += 1
        row = (self.gerber_name, self.value(form.S["quantity"]))
        if self.scenario == "other-board" and self.snapshots == 1:
            return [(f"kct-{'0' * 64}.zip", row[1])]
        if self.scenario == "other-quantity" and self.snapshots == 2:
            return [(row[0], "7")]
        if self.scenario == "generic-filename":
            return [("gerbers.zip", row[1])]
        if self.scenario == "missing-filename" and self.snapshots == 3:
            return [("", row[1])]
        if self.scenario == "duplicate-row" and self.snapshots == 3:
            return [row, row]
        return [row]


@pytest.mark.parametrize(
    "scenario,stop",
    [
        ("matching", ""),
        ("ordinary-cart", ""),
        ("other-board", "saved-cart-lines"),
        ("generic-filename", "saved-cart-lines"),
        ("other-quantity", "cart-lines"),
        ("missing-filename", "re-check-cart"),
        ("duplicate-row", "re-check-cart"),
        ("missing-upload-receipt", "saved-cart-binding"),
    ],
)
def test_pcb_checkout_from_signed_plan(env, tmp_path, monkeypatch, capsys, scenario, stop):  # noqa: F811
    _check_pcb_checkout(env, tmp_path, monkeypatch, capsys, scenario, stop, PcbOrderPage(scenario))


def _check_pcb_checkout(env, tmp_path, monkeypatch, capsys, scenario, stop, page):  # noqa: F811
    def offline(*args, **kwargs):
        pytest.fail("synthetic order attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    monkeypatch.setattr(jlc_env, "load_jlc_env", lambda *_args: None)
    monkeypatch.setattr(driver, "require_attended", lambda: None)
    monkeypatch.setattr(payment, "require_attended_checkout", lambda: None)
    monkeypatch.setattr(payment, "HUMAN_PACE_S", 0)
    monkeypatch.setattr(jlc_ledger, "default_ledger_dir", lambda: tmp_path / "orders")
    _stock(monkeypatch, {"C1": 100, "C2": 100})
    monkeypatch.setattr(driver, "connect_attended_page", lambda _port: (page, lambda: None))
    if scenario == "missing-upload-receipt":
        run_driver = driver.run_driver

        def missing_receipt(*args, **kwargs):
            site = run_driver(*args, **kwargs)
            site.uploaded_hashes.clear()
            return site

        monkeypatch.setattr(driver, "run_driver", missing_receipt)

    board = _released(env)
    workflow.sign_off_bundle(env["bundle"], board, "Fixture reviewer", stage="fab-review")
    mapping = tmp_path / "columns.json"
    mapping.write_text(json.dumps(asdict(form.MAPPING)))
    matched = tmp_path / "factory-matches.csv"
    matched.write_text("Refs,Selected,Catalog\nR1,yes,C1\nR2,yes,C1\nC1,yes,C2\n")
    answers = checkout.Answers()
    monkeypatch.setattr(
        builtins,
        "input",
        lambda prompt: str(matched) if prompt.startswith("Download JLC") else answers(prompt),
    )
    flags = [] if scenario == "ordinary-cart" else ["--checkout", "--approve-total", "USD 123.45"]
    rc = cli.main(
        [
            "submit-jlcpcb",
            *_argv(
                env,
                "--website",
                "--match-mapping",
                str(mapping),
                "--lock-dir",
                str(tmp_path / "locks"),
                "--thickness-mm",
                "1.6",
                "--outer-copper-oz",
                "1",
                "--inner-copper-oz",
                "1",
                *flags,
            ),
        ]
    )
    out = capsys.readouterr()
    assert rc == (2 if stop else 0), (out.out, out.err)
    (plan_file,) = env["out"].rglob("plan.json")
    plan = json.loads(plan_file.read_bytes())
    assert plan["board_quantity"] == 10
    assert plan["artifacts"]["gerber"]["output_name"] == "gerbers.zip"
    assert page.gerber_digest == plan["outputs"]["gerbers.zip"]["sha256"]
    assert checkout.S["pay_button"] not in page.clicks
    assert not jlc_ledger.OrderLedger().path.exists()
    if scenario == "ordinary-cart":
        assert page.gerber_name == "gerbers.zip" and page.snapshots == 0
        assert not list((tmp_path / "orders").rglob("checkout-receipt.json"))
        return
    digest = hashlib.sha256(plan_file.read_bytes()).hexdigest()
    assert page.gerber_name == f"kct-{digest}.zip"
    if scenario == "missing-upload-receipt":
        assert "saved-cart-binding" in out.err and page.snapshots == 0
    (receipt,) = (tmp_path / "orders").rglob("checkout-receipt.json")
    actual = json.loads(receipt.read_text())
    if stop:
        assert actual["state"] == "not-ordered" and actual["step"] == stop
    else:
        assert actual["state"] == "rehearsed" and actual["plan_sha256"] == digest
        assert actual["approved_total"] == "USD 123.45" and page.snapshots == 3


@pytest.mark.parametrize("binding", [None, PcbCartBinding("b" * 64, 10)])
def test_checkout_requires_binding_from_this_plan(tmp_path, monkeypatch, binding):
    monkeypatch.setattr(payment, "require_attended_checkout", lambda: None)
    page = checkout.FakeCheckoutPage(checkout._state())
    ledger = jlc_ledger.OrderLedger(tmp_path / "ledger")
    with pytest.raises(payment.CheckoutAbort) as caught:
        checkout._run(tmp_path, page, pcb_cart=binding, ledger=ledger)
    assert caught.value.step == "saved-cart-binding"
    assert not page.clicks and not ledger.path.exists()


def test_unreadable_frozen_gerber_stops_before_the_site_driver(tmp_path):
    with (
        pytest.raises(driver.DriverAbort) as caught,
        pcb_gerber_upload(tmp_path / "absent.zip", checkout.PCB),
    ):
        pytest.fail("an unavailable Gerber cannot be staged")
    assert caught.value.step == "prepare-checkout-upload"


@pytest.mark.parametrize("changed", ["USD 123.46", "EUR 123.45"])
def test_pcb_rehearsal_rechecks_price_after_buyer_approval(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(payment, "require_attended_checkout", lambda: None)
    page = checkout.FakeCheckoutPage(checkout._state())
    ledger = jlc_ledger.OrderLedger(tmp_path / "ledger")
    answers = checkout.Answers(typed_total="USD 123.45")

    def buyer(prompt):
        response = answers(prompt)
        if prompt.startswith("To approve"):
            page.state["elements"][checkout.S["order_total"]]["text"] = changed
            page.state["elements"][checkout.S["currency"]]["text"] = changed[:3]
        return response

    with pytest.raises(payment.CheckoutAbort) as caught:
        checkout._run(tmp_path, page, approval=None, pay_=False, ledger=ledger, answers=buyer)
    assert caught.value.step == "re-check-total"
    assert checkout.S["pay_button"] not in page.clicks and not ledger.path.exists()


@pytest.mark.parametrize("changed_field", ["board", "quantity", "unreadable"])
def test_change_during_final_pay_prompt_stops_before_attempt(tmp_path, monkeypatch, changed_field):
    monkeypatch.setattr(payment, "require_attended_checkout", lambda: None)
    page = checkout.FakeCheckoutPage(checkout._state())
    ledger = jlc_ledger.OrderLedger(tmp_path / "ledger")

    def change():
        row = page.state["elements"][checkout.S["cart_items"]]
        if changed_field == "board":
            row["options"] = [(f"kct-{'b' * 64}.zip", "10")]
        elif changed_field == "quantity":
            row["options"] = [(checkout.PCB.upload_name, "7")]
        else:
            del row["options"]
        return "y"

    with pytest.raises(payment.CheckoutAbort) as caught:
        checkout._run(
            tmp_path, page, ledger=ledger, answers=checkout.Answers(on_step={"pay": change})
        )
    assert caught.value.step == "re-check-cart"
    assert checkout.S["pay_button"] not in page.clicks and not ledger.path.exists()


@pytest.fixture(scope="module")
def offline_cart_page():
    playwright = pytest.importorskip("playwright.sync_api", reason="requires the submit extra")
    with playwright.sync_playwright() as engine:
        candidates = (
            engine.chromium.executable_path,
            shutil.which("google-chrome"),
            shutil.which("chromium"),
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        )
        chrome = next((path for path in candidates if path and Path(path).is_file()), None)
        if not chrome:
            pytest.skip("requires a local Chromium browser")
        browser = engine.chromium.launch(
            executable_path=chrome,
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        context = browser.new_context(offline=True, service_workers="block")
        requests = []
        context.route("**/*", lambda route: (requests.append(route.request.url), route.abort()))
        try:
            yield context.new_page()
            assert requests == []
        finally:
            browser.close()


NAME = '<span data-kct="pcb-gerber-name">{name}</span>'
COUNT = '<span data-kct="pcb-board-quantity">{count}</span>'
TABLE = '<table data-kct="cart-items">{}</table>'
CARDS = '<div data-kct="cart-items">{}</div>'
ROW = f"<tr><td>{NAME}</td><td>{COUNT}</td></tr>"
OTHER = "<tr><td>Another purchase</td><td>3</td></tr>"
BODY = f"<tbody>{ROW}</tbody>"
CARD = f"<div>{NAME}{COUNT}</div>"


@pytest.mark.parametrize(
    "markup,stop",
    [
        pytest.param(TABLE.format(BODY), "", id="one-table-row"),
        pytest.param(
            TABLE.format("<tbody></tbody>" + BODY + "<tbody></tbody>"),
            "",
            id="several-bodies-one-row",
        ),
        pytest.param(
            TABLE.format("<thead><tr><th>Board</th><th>Count</th></tr></thead>" + BODY),
            "",
            id="table-with-header",
        ),
        pytest.param(CARDS.format(CARD), "", id="flat-cart"),
        pytest.param(
            TABLE.format(f"<tbody>{ROW}{OTHER}</tbody>"), "saved-cart-lines", id="extra-in-body"
        ),
        pytest.param(
            TABLE.format(BODY + f"<tbody>{OTHER}</tbody>"),
            "saved-cart-lines",
            id="extra-in-second-body",
        ),
        pytest.param(
            TABLE.format(f"<tbody><tr><td>{NAME}</td></tr><tr><td>{COUNT}</td></tr></tbody>"),
            "saved-cart-lines",
            id="fields-in-different-rows",
        ),
        pytest.param(
            TABLE.format(BODY + f"<tbody style='display:none'>{OTHER}</tbody>"),
            "saved-cart-lines",
            id="hidden-extra-row",
        ),
        pytest.param(
            TABLE.format(BODY + f"<tfoot>{OTHER}</tfoot>"), "saved-cart-lines", id="unknown-footer"
        ),
        pytest.param(
            CARDS.format(CARD + "<div>Another purchase</div>"),
            "saved-cart-lines",
            id="extra-flat-row",
        ),
        pytest.param(
            CARDS.format("<div>" + CARD + "<div>Another purchase</div></div>"),
            "saved-cart-lines",
            id="unknown-wrapper",
        ),
        pytest.param(
            CARDS.format(
                f'<div role="row"><div role="row">{NAME}</div><div role="row">{COUNT}</div></div>'
            ),
            "saved-cart-lines",
            id="nested-rows",
        ),
        pytest.param(
            f'<article data-kct="cart-items">{CARD}</article>',
            "saved-cart-lines",
            id="unknown-cart",
        ),
    ],
)
def test_public_pcb_rehearsal_checks_actual_dom_rows(
    env,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
    offline_cart_page,
    markup,
    stop,  # noqa: F811
):
    adapter = driver._PlaywrightPage(offline_cart_page)

    class DomPage(PcbOrderPage):
        def pcb_cart_rows(self, selector):
            self.snapshots += 1
            offline_cart_page.set_content(
                markup.format(name=self.gerber_name, count=self.value(form.S["quantity"]))
            )
            return adapter.pcb_cart_rows(selector)

    _check_pcb_checkout(env, tmp_path, monkeypatch, capsys, "matching", stop, DomPage("matching"))
