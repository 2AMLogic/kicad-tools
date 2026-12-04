"""Public parts purchase gates against a synthetic signed bundle and factory export."""

import json
import sys

import pytest

from kicad_tools import manufacturers
from kicad_tools.cli import main as kct
from kicad_tools.cli import submit_jlcpcb_cmd as cmd
from kicad_tools.manufacturers import jlc_parts_cart as cart
from kicad_tools.manufacturers import jlc_payment as pay
from kicad_tools.manufacturers import jlc_site_driver as drv
from kicad_tools.manufacturers.jlc_ledger import OrderLedger
from tests.test_jlc_parts_cart import Answers, FakePartsPage
from tests.test_jlc_pcb_cart import offline_cart_page  # noqa: F401
from tests.test_submission_workflow import Source, env, run, write_manifest  # noqa: F401
from tests.test_submit_jlcpcb_cli import (
    _argv,
    _fresh_out,
    _no_browser,
    _parts_harness,
    _record_parts_order,
    _stock,
)

# ruff: noqa: F811

BUY = ("--website", "--checkout", "--buy-parts", "--approve-total", "USD 45.60")
DEFAULT_FIELDS = {"states", "review_page", "stock_blocked", "stock_failures"}


@pytest.mark.parametrize(
    "field,replacement,should_add",
    [
        pytest.param("part_result", None, True, id="steady"),
        pytest.param("part_result", "<span data-kct=part-result>C2</span>", False, id="wrong-code"),
        pytest.param(
            "part_result", "<span data-kct=part-result>C1</span>" * 2, False, id="two-results"
        ),
        pytest.param(
            "part_quantity", "<input data-kct=part-quantity value=25>", False, id="wrong-qty"
        ),
        pytest.param(
            "part_quantity",
            "<input data-kct=part-quantity value=20>" * 2,
            False,
            id="two-quantities",
        ),
        pytest.param("part_quantity", "", False, id="absent-quantity"),
        pytest.param(
            "part_quantity",
            "<input data-kct=part-quantity value=20 hidden>",
            False,
            id="hidden-quantity",
        ),
        pytest.param(
            "part_quantity",
            "<input data-kct=part-quantity value=20 hidden><input data-kct=part-quantity value=25>",
            False,
            id="hidden-correct-visible-wrong",
        ),
        pytest.param(
            "part_quantity",
            "<input data-kct=part-quantity value=25 hidden><input data-kct=part-quantity value=20>",
            True,
            id="hidden-stale-visible-correct",
        ),
    ],
)
def test_parts_add_uses_the_line_still_displayed_after_buyer_confirmation(
    env, monkeypatch, tmp_path, offline_cart_page, field, replacement, should_add
):
    _parts_harness(env, monkeypatch, tmp_path)
    page = offline_cart_page
    page.set_content("""
        <body data-path="parts">
        <input data-kct="part-search"><button data-kct="part-search-button">Search</button>
        <span data-kct="part-result">C1</span><input data-kct="part-quantity">
        <button data-kct="add-to-cart" onclick="
            this.dataset.clicked = 'yes';
            const code = document.querySelector('[data-kct=part-result]:not([hidden])')?.innerText;
            const qty = document.querySelector('[data-kct=part-quantity]:not([hidden])')?.value;
            saved.textContent = reviewed.textContent = code + ' x' + qty;
        ">Add</button>
        <button data-kct="parts-cart-button" onclick="document.body.dataset.path='shoppingCart'">Cart</button>
        <div data-kct="parts-cart-lines"><p id="saved"></p></div>
        <span data-kct="parts-subtotal">42.00</span>
        <button data-kct="checkout" onclick="document.body.dataset.path='user-center/checkout'">Checkout</button>
        <div data-kct="cart-items"><p id="reviewed"></p></div>
        <button data-kct="saved-payment-method">Saved method</button>
        <span data-kct="currency">USD</span><span data-kct="order-total">45.60</span>
        <button data-kct="pay" onclick="this.dataset.clicked='yes'">Pay</button>
    """)

    class LocalPartsPage(drv._PlaywrightPage):
        @property
        def url(self):
            return "https://jlcpcb.com/" + page.locator("body").get_attribute("data-path")

    browser = LocalPartsPage(page)
    monkeypatch.setattr(drv, "connect_attended_page", lambda port: (browser, lambda: None))
    pending_refresh = False
    refreshed = False

    def confirm_add():
        nonlocal pending_refresh
        assert page.locator(cart.PARTS_SELECTORS["part_result"]).inner_text() == "C1"
        assert page.locator(cart.PARTS_SELECTORS["part_quantity"]).input_value() == "20"
        pending_refresh = True
        return "y"

    buyer = Answers(on_step={"add-C1": confirm_add})

    def answer(prompt):
        return str(tmp_path / "factory.csv") if prompt.startswith("Download JLC") else buyer(prompt)

    def pace(seconds):
        nonlocal pending_refresh, refreshed
        if pending_refresh:
            if replacement is not None:
                page.locator(cart.PARTS_SELECTORS[field]).evaluate(
                    "(field, markup) => field.outerHTML = markup", replacement
                )
            refreshed = True
            pending_refresh = False

    purchase = cart.run_parts_purchase
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(cart, "run_parts_purchase", lambda *a, **kw: purchase(*a, **kw, sleep=pace))
    args = [
        *BUY,
        "--match-mapping",
        str(tmp_path / "mapping.json"),
        "--lock-dir",
        str(tmp_path / "locks"),
    ]
    rc = kct(["submit-jlcpcb", *_argv(env, *args)])
    assert refreshed
    (receipt_path,) = (tmp_path / "home-orders").rglob("parts-cart-receipt.json")
    receipt = json.loads(receipt_path.read_text())
    clicked = page.locator(cart.PARTS_SELECTORS["add_to_cart"]).get_attribute("data-clicked")
    if should_add:
        assert rc == 0 and receipt["state"] == "rehearsed"
        assert clicked == "yes" and page.locator("#saved").inner_text() == "C1 x20"
    else:
        assert rc == 2 and receipt["step"] == "add-C1"
        assert clicked is None and page.locator("#saved").inner_text() == ""
    assert page.locator(pay.CHECKOUT_SELECTORS["pay_button"]).get_attribute("data-clicked") is None
    assert list(OrderLedger().events()) == []


@pytest.mark.parametrize(
    "case,message,asked",
    [
        ("no-fab", "signed fab review", False),
        ("unsigned-rehearsal", "signed fab review", False),
        ("stale-fab", "gerber", False),
        ("no-mapping", "--match-mapping", False),
        ("missing-mapping", "column mapping", False),
        ("malformed-mapping", "column mapping", False),
        ("unusable-mapping", "column mapping", True),
        ("missing-export", "export", True),
        ("wrong-catalog", "selection differs", True),
        ("purchase-subset", "selection differs", True),
        ("changed-expected", "frozen plan", False),
    ],
)
def test_new_purchase_requires_bound_review_and_complete_factory_match(
    env, monkeypatch, tmp_path, capsys, case, message, asked
):
    _parts_harness(env, monkeypatch, tmp_path)
    _no_browser(monkeypatch)
    mapping = tmp_path / "mapping.json"
    csv = tmp_path / "factory.csv"
    args = list(BUY)
    if case != "unsigned-rehearsal":
        args.append("--pay")
    if case != "no-mapping":
        args.extend(("--match-mapping", str(mapping)))
    if case in ("no-fab", "unsigned-rehearsal"):
        write_manifest(env)
    elif case == "stale-fab":
        manifest = env["bundle"] / "manifest.json"
        doc = json.loads(manifest.read_text())
        doc["tapeout"]["fab_review_signoff"]["gerber_sha256"] = "f" * 64
        manifest.write_text(json.dumps(doc))
    elif case == "missing-mapping":
        mapping.unlink()
    elif case == "malformed-mapping":
        mapping.write_text("[]")
    elif case == "unusable-mapping":
        schema = json.loads(mapping.read_text())
        mapping.write_text(json.dumps({**schema, "identity": []}))
    elif case == "missing-export":
        csv.unlink()
    elif case == "wrong-catalog":
        csv.write_text(csv.read_text().replace("C1,yes,C2", "C1,yes,C999"))
    elif case == "purchase-subset":
        csv.write_text(csv.read_text().replace("C1,yes,C2\n", ""))
    elif case == "changed-expected":
        submission = cmd.run_submission

        def changed(**kwargs):
            result = submission(**kwargs)
            path = result.plan.directory / "expected-matches.json"
            path.chmod(0o600)
            path.write_text("[]")
            return result

        monkeypatch.setattr(cmd, "run_submission", changed)

    prompts = []

    def choose_export(prompt):
        assert prompt.startswith("Download JLC")
        prompts.append(prompt)
        return str(csv)

    monkeypatch.setattr("builtins.input", choose_export)
    assert kct(["submit-jlcpcb", *_argv(env, *args)]) == 2
    assert message in capsys.readouterr().err
    assert len(prompts) == int(asked)
    assert not (tmp_path / "home-orders").exists()


@pytest.mark.parametrize("pay_now", [False, True])
def test_confirmed_factory_match_reaches_only_the_parts_cart(
    env, monkeypatch, tmp_path, capsys, pay_now
):
    _parts_harness(env, monkeypatch, tmp_path)
    monkeypatch.setattr(pay, "HUMAN_PACE_S", 0)
    page = FakePartsPage(subtotal="$42.00")
    steps = []

    def attach(port):
        assert steps == ["factory export"]
        steps.append("attach")
        return page, lambda: None

    monkeypatch.setattr(drv, "connect_attended_page", attach)
    monkeypatch.setattr(drv, "run_driver", lambda *a, **k: pytest.fail("PCB cart opened"))
    answers = Answers()

    def answer(prompt):
        if prompt.startswith("Download JLC"):
            steps.append("factory export")
            return str(tmp_path / "factory.csv")
        return answers(prompt)

    monkeypatch.setattr("builtins.input", answer)
    args = [
        *BUY,
        "--match-mapping",
        str(tmp_path / "mapping.json"),
        "--lock-dir",
        str(tmp_path / "locks"),
    ]
    if pay_now:
        args.append("--pay")
    assert kct(["submit-jlcpcb", *_argv(env, *args)]) == 0
    assert steps == ["factory export", "attach"]
    assert page.added == {"C1": 20}
    assert page.clicks.count(pay.CHECKOUT_SELECTORS["pay_button"]) == int(pay_now)
    events = list(OrderLedger().events())
    if pay_now:
        assert [event["event"] for event in events] == ["payment-attempted", "ordered"]
        order = events[-1]
        assert order["kind"] == "parts_cart"
        assert order["parts"] == [{"catalog_id": "C1", "quantity": 20}]
        assert order["charged_total"] == "USD 45.60"
        assert "next run: add --inventory-covered C1" in capsys.readouterr().out
        assert (
            kct(
                [
                    "submit-jlcpcb",
                    *_argv(_fresh_out(env, "dry-again"), "--dry-run", "--format", "json"),
                ]
            )
            == 1
        )
        payload = json.loads(capsys.readouterr().out)
        assert set(payload) == DEFAULT_FIELDS | {"parts_ordered"}
        assert payload["parts_ordered"] == ["C1"]
        assert page.clicks.count(pay.CHECKOUT_SELECTORS["pay_button"]) == 1
    else:
        assert events == []


@pytest.mark.parametrize("case,rc", [("in-stock", 0), ("covered", 0), ("ordered", 1)])
def test_no_new_purchase_needs_no_fab_review_or_export(
    env, monkeypatch, tmp_path, capsys, case, rc
):
    stock = {"C1": 100 if case == "in-stock" else 5, "C2": 100}
    _parts_harness(env, monkeypatch, tmp_path, stock=stock)
    write_manifest(env)  # release only
    _no_browser(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("no purchase may ask for a CSV"))
    args = [*BUY, "--pay"]
    if case == "covered":
        args += ["--inventory-covered", "C1"]
    if case == "ordered":
        previous = run(env, Source(stock), dry_run=True)
        _record_parts_order(tmp_path, previous.plan.sha256)
        _fresh_out(env, "out2")
    ledger = OrderLedger()
    before = list(ledger.events())
    assert kct(["submit-jlcpcb", *_argv(env, *args)]) == rc
    assert "nothing to buy" in capsys.readouterr().out
    assert list(ledger.events()) == before


@pytest.mark.parametrize("stock,rc", [({"C1": 100, "C2": 100}, 0), ({"C1": 5, "C2": 100}, 1)])
def test_default_dry_run_preserves_json_without_loading_checkout(
    env, monkeypatch, tmp_path, capsys, stock, rc
):
    from kicad_tools.manufacturers import jlc_ledger

    write_manifest(env)
    _stock(monkeypatch, stock)
    monkeypatch.setattr(jlc_ledger, "default_ledger_dir", lambda: tmp_path / "home-orders")
    for name in (
        "jlc_payment",
        "jlc_pcb_cart",
        "jlc_parts_cart",
        "jlc_supplement",
        "jlc_site_driver",
    ):
        monkeypatch.delattr(manufacturers, name, raising=False)
        monkeypatch.setitem(sys.modules, f"kicad_tools.manufacturers.{name}", None)
    assert kct(["submit-jlcpcb", *_argv(env, "--dry-run", "--format", "json")]) == rc
    assert set(json.loads(capsys.readouterr().out)) == DEFAULT_FIELDS
    assert not (tmp_path / "home-orders").exists()


@pytest.mark.parametrize(
    "event,kind,other_plan",
    [
        ("payment-unconfirmed", "parts_cart", False),
        ("ordered", "pcb-pcba", False),
        ("ordered", "parts_cart", True),
    ],
)
def test_dry_run_omits_parts_hint_for_unconfirmed_or_unrelated_orders(
    env, monkeypatch, tmp_path, capsys, event, kind, other_plan
):
    from kicad_tools.manufacturers import jlc_ledger

    stock = {"C1": 5, "C2": 100}
    write_manifest(env)
    _stock(monkeypatch, stock)
    monkeypatch.setattr(jlc_ledger, "default_ledger_dir", lambda: tmp_path / "home-orders")
    previous = run(env, Source(stock), dry_run=True)
    OrderLedger().append(
        event,
        "1" * 64,
        kind=kind,
        for_plan_sha256="f" * 64 if other_plan else previous.plan.sha256,
        parts=[{"catalog_id": "C1", "quantity": 20}],
    )
    assert (
        kct(
            ["submit-jlcpcb", *_argv(_fresh_out(env, "dry-again"), "--dry-run", "--format", "json")]
        )
        == 1
    )
    assert set(json.loads(capsys.readouterr().out)) == DEFAULT_FIELDS
