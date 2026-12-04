"""Attended pre-order supplements exercised with synthetic pages and a private test ledger."""

import json

import pytest

from kicad_tools.cli import main as kct
from kicad_tools.cli import submit_jlcpcb_cmd as cmd
from kicad_tools.manufacturers import jlc_payment as pay
from kicad_tools.manufacturers import jlc_site_driver as drv
from kicad_tools.manufacturers.jlc_ledger import OrderLedger
from kicad_tools.manufacturers.jlc_supplement import SupplementLine
from tests.test_jlc_payment import Answers, FakeCheckoutPage, _state, _write_card
from tests.test_jlc_pcb_cart import offline_cart_page  # noqa: F401
from tests.test_submission_workflow import env, write_manifest  # noqa: F401
from tests.test_submit_jlcpcb_cli import _argv, _stock

S = pay.CHECKOUT_SELECTORS
LINE = SupplementLine("PO-12345/1", frozenset({"C1", "C2"}))


def page_for(line=LINE):
    state = _state(total="USD 5.25", charged="USD 5.25")
    state["elements"].update(
        {
            S["cart_items"]: {"options": [f"Pre-order {line.reference}"]},
            S["supplement_lines"]: {"options": [line.reference]},
            S["supplement_catalog"]: {"text": "C1"},
            S["supplement_estimate"]: {"text": "USD 12.00"},
            S["supplement_final"]: {"text": "USD 17.00"},
            S["supplement_due"]: {"text": "USD 5.00"},
            S["supplement_checkout"]: {},
            S["confirmed_supplement"]: {"text": line.reference},
        }
    )
    return FakeCheckoutPage(state)


@pytest.fixture
def attended(monkeypatch):
    monkeypatch.setattr(pay, "require_attended_checkout", lambda: None)


def checkout(
    tmp_path,
    page,
    *,
    line=LINE,
    pcb_cart=None,
    plan="a" * 64,
    approval="USD 5.25",
    clicks=True,
    answers=None,
    card=None,
):
    messages = []
    outcome = pay.run_checkout(
        page,
        plan_sha256=plan,
        approval=pay.Approval(pay.parse_approval(approval))
        if isinstance(approval, str)
        else approval,
        ledger=OrderLedger(tmp_path / "orders"),
        ask=answers or Answers(),
        say=messages.append,
        shots_dir=tmp_path / "shots",
        pay=clicks,
        card_file=card,
        supplement=line,
        pcb_cart=pcb_cart,
        sleep=lambda _: None,
    )
    return outcome, messages


def test_one_plan_has_distinct_pcb_parts_and_supplement_obligations(tmp_path, attended):
    from kicad_tools.manufacturers import jlc_parts_cart
    from tests.test_jlc_parts_cart import PLAN, TWO_LINES, FakePartsPage
    from tests.test_jlc_parts_cart import _run as buy_parts

    ledger = OrderLedger(tmp_path / "orders")
    binding = pay.PcbCartBinding(PLAN, 10)
    pcb, _ = checkout(
        tmp_path,
        FakeCheckoutPage(_state(pcb=binding)),
        line=None,
        pcb_cart=binding,
        plan=PLAN,
        approval="USD 123.45",
    )
    supplement, _ = checkout(tmp_path, page_for(), plan=PLAN)
    parts, _, _ = buy_parts(tmp_path, FakePartsPage(), ledger=ledger)
    assert (pcb.state, supplement.state, parts.state) == ("ordered", "ordered", "ordered")
    keys = {PLAN, LINE.payment_key, jlc_parts_cart.purchase_key(PLAN, TWO_LINES)}
    assert len(keys) == 3
    assert all(ledger.plan_status(key).state == "ordered" for key in keys)
    orders = [event for event in ledger.events() if event["event"] == "ordered"]
    assert [(e["kind"], e["charged_total"]) for e in orders] == [
        ("pcb-pcba", "USD 123.45"),
        ("preorder-supplement", "USD 5.25"),
        ("parts_cart", "USD 45.60"),
    ]
    assert set(jlc_parts_cart.covered_from_ledger(ledger, PLAN)) == {"C123", "C456"}
    assert buy_parts(tmp_path, FakePartsPage(), ledger=ledger)[0].state == "nothing-to-buy"
    with pytest.raises(pay.CheckoutAbort, match="already ordered"):
        checkout(tmp_path, page_for(), plan="e" * 64)
    with pytest.raises(pay.CheckoutAbort, match="already ordered"):
        checkout(
            tmp_path,
            FakeCheckoutPage(_state(pcb=binding)),
            line=None,
            pcb_cart=binding,
            plan=PLAN,
            approval="USD 123.45",
        )
    assert len(list(ledger.events())) == 6


def test_supplement_requires_opt_in_checkout(capsys):
    rc = cmd.main(
        [
            "bundle",
            "--board",
            "board",
            "--schematic",
            "sch",
            "-o",
            "out",
            "--website",
            "--supplement-line",
            "PO-12345/1",
        ]
    )
    assert rc == 2
    assert "--checkout" in capsys.readouterr().err


def test_quote_then_pay_once_across_plans(tmp_path, attended):
    quote = page_for()
    outcome, messages = checkout(tmp_path, quote, approval=None, clicks=False)
    assert outcome.state == "reported" and not quote.clicks
    assert "original USD 12.00, final USD 17.00, supplement due USD 5.00" in " ".join(messages)
    assert "cannot be cancelled once quoted" in " ".join(messages)
    rehearsal = page_for()
    outcome, _ = checkout(tmp_path, rehearsal, clicks=False)
    assert outcome.state == "rehearsed" and S["pay_button"] not in rehearsal.clicks
    assert list(OrderLedger(tmp_path / "orders").events()) == []
    paid = page_for()
    outcome, _ = checkout(tmp_path, paid)
    assert outcome.state == "ordered" and outcome.charged_total == "USD 5.25"
    assert (
        outcome.as_dict()["preorder_line"] == LINE.reference
        and outcome.as_dict()["payment_key"] == LINE.payment_key
    )
    events = list(OrderLedger(tmp_path / "orders").events())
    assert [event["event"] for event in events] == ["payment-attempted", "ordered"]
    assert all(
        event["kind"] == "preorder-supplement" and event["preorder_line"] == LINE.reference
        for event in events
    )
    assert events[-1]["order_id"] == outcome.order_id and events[-1]["plan_sha256"] == "a" * 64
    assert OrderLedger(tmp_path / "orders").plan_status("a" * 64).state == "not-ordered"
    again = page_for()
    with pytest.raises(pay.CheckoutAbort, match="already ordered"):
        checkout(tmp_path, again, plan="b" * 64)
    assert not again.clicks
    report, messages = checkout(tmp_path, again, plan="b" * 64, approval=None, clicks=False)
    assert report.state == "reported" and not again.clicks
    assert "already ordered" in " ".join(messages)
    other = SupplementLine("PO-12345/2", LINE.catalog_ids)
    assert checkout(tmp_path, page_for(other), line=other)[0].state == "ordered"


@pytest.mark.parametrize(
    "key,value",
    [
        ("supplement_lines", ["PO-12345/1", "OTHER/9"]),
        ("supplement_catalog", "C999"),
        ("supplement_final", "USD 11.00"),
        ("supplement_due", "EUR 5.00"),
        ("supplement_due", "USD -3.00"),
    ],
)
def test_wrong_or_malformed_quote_stops_before_checkout(tmp_path, attended, key, value):
    page = page_for()
    page.state["elements"][S[key]] = {"options" if key == "supplement_lines" else "text": value}
    with pytest.raises(pay.CheckoutAbort):
        checkout(tmp_path, page)
    assert not page.clicks


def test_zero_balance_does_not_open_checkout_even_with_pay(tmp_path, attended):
    page = page_for()
    page.state["elements"][S["supplement_due"]]["text"] = "USD 0.00"
    result, messages = checkout(tmp_path, page)
    assert result.state == "reported" and not page.clicks
    assert "supplement due USD 0.00" in " ".join(messages)
    assert list(OrderLedger(tmp_path / "orders").events()) == []


@pytest.mark.parametrize(
    "key,value",
    [
        ("order_total", "USD 5.26"),
        ("order_total", "EUR 5.25"),
        ("supplement_lines", ["PO-12345/2"]),
        ("supplement_catalog", "C2"),
    ],
)
def test_rechecks_total_and_obligation_after_final_pause(tmp_path, attended, key, value):
    page = page_for()

    def change_page():
        page.state["elements"][S[key]] = {"options" if key == "supplement_lines" else "text": value}
        if value == "EUR 5.25":
            page.state["elements"][S["currency"]]["text"] = "EUR"
        return "y"

    with pytest.raises(pay.CheckoutAbort):
        checkout(tmp_path, page, answers=Answers(on_step={"pay": change_page}))
    assert S["pay_button"] not in page.clicks and not list(
        OrderLedger(tmp_path / "orders").events()
    )


@pytest.mark.parametrize("key", ["cart_items", "supplement_lines"])
def test_both_sets_of_rows_must_supply_unambiguous_visible_evidence(
    tmp_path, attended, monkeypatch, key
):
    page = page_for()
    visible = page.cart_text_rows

    def visible_rows(selector):
        if selector == S[key]:
            return []  # the visible-row adapter found ambiguous roots or an unreadable row
        return visible(selector)

    monkeypatch.setattr(page, "cart_text_rows", visible_rows)
    monkeypatch.setattr(
        page, "options", lambda _: pytest.fail("generic chip options read at payment")
    )
    with pytest.raises(pay.CheckoutAbort):
        checkout(tmp_path, page, clicks=False)
    assert S["saved_payment_method"] not in page.clicks and S["pay_button"] not in page.clicks
    assert not list(OrderLedger(tmp_path / "orders").events())


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [f"Pre-order {LINE.reference}", "PCB/PCBA gerbers.zip x10"],
        [f"Pre-order {LINE.reference}", f"Pre-order {LINE.reference}"],
        ["PCB/PCBA gerbers.zip x10"],
        ["Pre-order PO-12345/10"],
        [f"Pre-order {LINE.reference} and unrelated PCB"],
    ],
)
def test_whole_cart_must_identify_only_that_supplement(tmp_path, attended, rows):
    page = page_for()
    page.state["elements"][S["cart_items"]]["options"] = rows
    with pytest.raises(pay.CheckoutAbort, match="contain only pre-order"):
        checkout(tmp_path, page, clicks=False)
    assert S["saved_payment_method"] not in page.clicks
    assert S["pay_button"] not in page.clicks and not list(
        OrderLedger(tmp_path / "orders").events()
    )


@pytest.mark.parametrize("clicks", [False, True])
@pytest.mark.parametrize(
    "mutation",
    ["mixed-cart", "wrong-line", "changed-quote", "changed-final-total", "changed-currency"],
)
def test_both_modes_recheck_complete_obligation_and_final_total_after_approval(
    tmp_path, attended, clicks, mutation
):
    page = page_for()
    elems = page.state["elements"]
    answers = Answers(typed_total="USD 5.25")

    def ask(prompt):
        if prompt.startswith("To approve"):
            if mutation == "mixed-cart":
                elems[S["cart_items"]]["options"].append("Unrelated PCB/PCBA")
            elif mutation == "wrong-line":
                elems[S["supplement_lines"]]["options"] = ["PO-12345/2"]
            elif mutation == "changed-quote":
                elems[S["supplement_final"]]["text"] = "USD 18.00"
            elif mutation == "changed-final-total":
                elems[S["order_total"]]["text"] = "USD 5.26"
            else:
                elems[S["order_total"]]["text"] = "EUR 5.25"
                elems[S["currency"]]["text"] = "EUR"
        return answers(prompt)

    with pytest.raises(pay.CheckoutAbort):
        checkout(tmp_path, page, approval=pay.Approval(), clicks=clicks, answers=ask)
    assert S["pay_button"] not in page.clicks and not list(
        OrderLedger(tmp_path / "orders").events()
    )


@pytest.mark.parametrize("kind", ["cart-items", "supplement-lines"])
@pytest.mark.parametrize(
    "html,valid",
    [
        ('<div data-kct="{kind}"><p>{target}</p></div>', True),
        ('<ul data-kct="{kind}"><li><strong>{target}</strong></li></ul>', True),
        (
            '<table data-kct="{kind}"><thead><tr><th>Line</th></tr></thead><tbody></tbody>'
            "<tbody><tr><td><span>{target}</span></td></tr></tbody></table>",
            True,
        ),
        ('<table><tbody data-kct="{kind}"><tr><td>{target}</td></tr></tbody></table>', True),
        (
            '<div data-kct="{kind}" hidden><p>{target}</p></div>'
            '<div data-kct="{kind}"><p>Foreign order</p></div>',
            False,
        ),
        (
            '<div data-kct="{kind}"><p>{target}</p></div>'
            '<div data-kct="{kind}"><p>{target}</p></div>',
            False,
        ),
        ('<div data-kct="{kind}"><p hidden>{target}</p></div>', False),
        ('<div data-kct="{kind}"><p><span style="opacity:0">{target}</span></p></div>', False),
        ('<div data-kct="{kind}"><p aria-hidden="true">{target}</p></div>', False),
        ('<div data-kct="{kind}"><p><span style="font-size:0">{target}</span></p></div>', False),
        (
            '<table data-kct="{kind}"><tbody><tr><td>{target}</td></tr></tbody>'
            '<tbody><tr><td><button aria-label="Another order"></button></td></tr></tbody></table>',
            False,
        ),
        (
            '<table data-kct="{kind}"><tbody><tr><td>{target}</td></tr><tr hidden>'
            "<td>Foreign order</td></tr></tbody></table>",
            False,
        ),
        ('<div data-kct="{kind}"><div><p>{target}</p><p></p></div></div>', False),
        ('<article data-kct="{kind}"><p>{target}</p></article>', False),
    ],
)
def test_visible_dom_rows_bind_the_quote_and_whole_checkout(
    tmp_path,
    attended,
    monkeypatch,
    offline_cart_page,  # noqa: F811
    kind,
    html,
    valid,
):
    other = "supplement-lines" if kind == "cart-items" else "cart-items"
    markup = html.format(kind=kind, target=LINE.reference)
    offline_cart_page.set_content(markup + f'<div data-kct="{other}"><p>{LINE.reference}</p></div>')
    fixture = page_for()
    adapter = drv._PlaywrightPage(offline_cart_page)
    monkeypatch.setattr(fixture, "cart_text_rows", adapter.cart_text_rows)
    if valid:
        assert checkout(tmp_path, fixture, clicks=False)[0].state == "rehearsed"
    else:
        with pytest.raises(pay.CheckoutAbort):
            checkout(tmp_path, fixture, clicks=False)
        assert S["saved_payment_method"] not in fixture.clicks
    assert S["pay_button"] not in fixture.clicks
    assert not list(OrderLedger(tmp_path / "orders").events())


@pytest.mark.parametrize("key", ["supplement-lines", "cart-items"])
@pytest.mark.parametrize("clicks", [False, True])
def test_visible_rows_are_rechecked_after_approval(
    tmp_path,
    attended,
    monkeypatch,
    offline_cart_page,  # noqa: F811
    key,
    clicks,
):
    markup = "".join(
        f'<div data-kct="{k}"><p>{LINE.reference}</p></div>'
        for k in ("cart-items", "supplement-lines")
    )
    offline_cart_page.set_content(markup)
    fixture = page_for()
    adapter = drv._PlaywrightPage(offline_cart_page)
    monkeypatch.setattr(fixture, "cart_text_rows", adapter.cart_text_rows)
    answers = Answers(typed_total="USD 5.25")

    def ask(prompt):
        if prompt.startswith("To approve"):
            offline_cart_page.locator(f"[data-kct={key}] p").evaluate("row => row.hidden = true")
        return answers(prompt)

    with pytest.raises(pay.CheckoutAbort):
        checkout(tmp_path, fixture, approval=pay.Approval(), clicks=clicks, answers=ask)
    assert S["pay_button"] not in fixture.clicks and not list(
        OrderLedger(tmp_path / "orders").events()
    )


def test_new_pcb_row_at_final_pay_prompt_stops_before_any_journal_entry(tmp_path, attended):
    page = page_for()

    def add_pcb():
        page.state["elements"][S["cart_items"]]["options"].append("Unrelated PCB/PCBA")
        return "y"

    with pytest.raises(pay.CheckoutAbort, match="contain only pre-order"):
        checkout(tmp_path, page, answers=Answers(on_step={"pay": add_pcb}))
    assert S["pay_button"] not in page.clicks and not list(
        OrderLedger(tmp_path / "orders").events()
    )


def test_final_approval_must_include_fees(tmp_path, attended):
    page = page_for()
    with pytest.raises(pay.CheckoutAbort, match=r"USD 5.25.*USD 5.00"):
        checkout(tmp_path, page, approval="USD 5.00")
    assert S["pay_button"] not in page.clicks


@pytest.mark.parametrize("confirmation", ["wrong-line", "missing-marker", "timeout"])
def test_uncertain_confirmation_is_never_retried(tmp_path, attended, confirmation):
    page = page_for()
    if confirmation == "wrong-line":
        page.state["elements"][S["confirmed_supplement"]]["text"] = "PO-99999/9"
    elif confirmation == "missing-marker":
        del page.state["elements"][S["confirmed_supplement"]]
    else:
        page.after_pay = "raise"
    with pytest.raises(pay.PaymentUnconfirmed, match="Check your JLCPCB account"):
        checkout(tmp_path, page)
    assert page.clicks.count(S["pay_button"]) == 1
    assert [e["event"] for e in OrderLedger(tmp_path / "orders").events()] == [
        "payment-attempted",
        "payment-unconfirmed",
    ]
    retry = page_for()
    with pytest.raises(pay.CheckoutAbort, match="never confirmed"):
        checkout(tmp_path, retry, plan="b" * 64)
    assert not retry.clicks


def test_protected_card_does_not_leak_into_supplement_evidence(tmp_path, attended):
    from tests.test_jlc_payment import CARD_NAME, CARD_NUMBER

    card = _write_card(tmp_path / "outside")
    page = page_for()
    result, said = checkout(tmp_path, page, card=card)
    assert result.state == "ordered" and result.payment_method == "card-file"
    receipt = json.dumps(result.as_dict())
    evidence = (
        receipt
        + " ".join(said)
        + "".join(
            path.read_text() for name in ("orders", "shots") for path in (tmp_path / name).glob("*")
        )
    )
    for secret in (CARD_NAME, CARD_NUMBER):
        assert secret not in evidence


def _supplement_argv(env, monkeypatch, tmp_path, page, mode):  # noqa: F811
    from kicad_tools.manufacturers import jlc_ledger

    write_manifest(env)
    manifest = env["bundle"] / "manifest.json"
    doc = json.loads(manifest.read_text())
    if mode != "unsigned":
        doc["tapeout"]["fab_review_signoff"] = {
            "reviewer": "Buyer",
            "signed_at": "2026-12-01T12:00:00Z",
            "gerber_sha256": doc["files"]["gerbers.zip"]["sha256"],
        }
        manifest.write_text(json.dumps(doc))
    _stock(monkeypatch, {})  # An already quoted part need not be in stock.
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps(
            {
                "reference": "Ref",
                "selected": "Chosen",
                "selected_values": ["Y"],
                "unselected_values": ["N"],
                "catalog_id": "Catalog",
                "identity": "catalog_id",
            }
        )
    )
    csv = tmp_path / "factory.csv"
    csv.write_text(
        "Ref,Chosen,Catalog\nR1,Y,C1\nR2,Y,C1\nC1,Y,"
        + ("C999" if mode == "bad-match" else "C2")
        + "\n"
    )
    monkeypatch.setattr(jlc_ledger, "default_ledger_dir", lambda: tmp_path / "orders")
    monkeypatch.setattr(drv, "require_attended", lambda: None)
    monkeypatch.setattr(drv, "connect_attended_page", lambda port: (page, lambda: None))
    monkeypatch.setattr(drv, "run_driver", lambda *a, **kw: pytest.fail("a PCB cart was created"))
    monkeypatch.setattr(pay, "HUMAN_PACE_S", 0)
    answers = Answers(typed_total="USD 5.25")
    monkeypatch.setattr(
        "builtins.input", lambda p: str(csv) if p.startswith("Download JLC") else answers(p)
    )
    extra = [
        "--website",
        "--checkout",
        "--supplement-line",
        LINE.reference,
        "--match-mapping",
        str(mapping),
        "--lock-dir",
        str(tmp_path / "locks"),
    ]
    if mode == "pay":
        extra += ["--approve-total", "USD 5.25", "--pay"]
    if mode == "rehearsal":
        extra += ["--auto"]
    return ["submit-jlcpcb", *_argv(env, *extra)]


@pytest.mark.parametrize(
    "mode,expected",
    [("report", 0), ("rehearsal", 0), ("pay", 0), ("bad-match", 2), ("unsigned", 2)],
)
def test_public_entry_reads_the_existing_line_without_saving_a_cart(
    env,  # noqa: F811
    monkeypatch,
    tmp_path,
    capsys,
    mode,
    expected,
    attended,
):
    page = page_for()
    assert kct(_supplement_argv(env, monkeypatch, tmp_path, page, mode)) == expected
    cap = capsys.readouterr()
    if mode in ("bad-match", "unsigned"):
        assert not page.clicks and not (tmp_path / "orders").exists()
        assert "REFUSED:" in cap.err
        return
    assert "original USD 12.00, final USD 17.00, supplement due USD 5.00" in cap.out
    assert page.clicks.count(S["pay_button"]) == int(mode == "pay")
    (receipt,) = (tmp_path / "orders" / "checkout").glob("*/checkout-receipt.json")
    assert (
        json.loads(receipt.read_text())["state"]
        == {"report": "reported", "pay": "ordered", "rehearsal": "rehearsed"}[mode]
    )
    assert not list(env["out"].rglob("checkout-receipt.json"))


def _display_field(dom, fixture, key, layout):
    """Delegate one fixture selector to the actual browser reader."""
    selector = S[key]
    attribute = selector[1:-1]
    value = fixture.state["elements"][selector].get("text", "Confirmed")
    field = f"<strong {attribute}>{value}</strong>"
    layouts = {
        "visible": field,
        "loading": f"<p>Loading</p><div hidden>{field}</div>",
        "responsive": f"<span hidden {attribute}>Private placeholder</span>{field}",
        "duplicate": field + field,
        "transparent": f'<span style="opacity:0">{field}</span>',
        "aria-hidden": f'<div aria-hidden="true">{field}</div>',
        "zero-size": f'<span {attribute}><small style="font-size:0">{value}</small></span>',
    }
    dom.set_content(layouts[layout])
    adapter = drv._PlaywrightPage(dom)
    original = fixture.text
    fixture.text = lambda sel: adapter.text(sel) if sel == selector else original(sel)
    if key == "order_confirmed":
        fixture.visible_marker = adapter.visible_marker


@pytest.mark.parametrize(
    "key",
    ["supplement_catalog", "supplement_estimate", "supplement_final", "supplement_due", "currency"],
)
@pytest.mark.parametrize("layout", ["visible", "loading", "responsive", "duplicate"])
def test_public_report_uses_one_displayed_quote_field(
    env,  # noqa: F811
    monkeypatch,
    tmp_path,
    capsys,
    attended,
    offline_cart_page,  # noqa: F811
    key,
    layout,
):
    page = page_for()
    _display_field(offline_cart_page, page, key, layout)
    rc = kct(_supplement_argv(env, monkeypatch, tmp_path, page, "report"))
    output = capsys.readouterr()
    if layout in ("visible", "responsive"):
        assert rc == 0 and "supplement due USD 5.00" in output.out
    else:
        assert rc == 2 and key in output.err and "supplement due USD 5.00" not in output.out
    assert "Private placeholder" not in output.err
    assert not page.clicks and not list(OrderLedger(tmp_path / "orders").events())


@pytest.mark.parametrize("adapter_error", [False, True])
def test_unreadable_quote_never_echoes_raw_field_data(tmp_path, attended, adapter_error):
    page = page_for()
    original = page.text
    sentinel = "private fixture contents"

    def read(selector):
        if selector != S["supplement_due"]:
            return original(selector)
        if adapter_error:
            raise RuntimeError(sentinel)
        return sentinel

    page.text = read
    with pytest.raises(pay.CheckoutAbort) as error:
        checkout(tmp_path, page, approval=None, clicks=False)
    assert error.value.step == "supplement_due" and sentinel not in str(error.value)
    assert error.value.__context__ is None
    assert not page.clicks and not list(OrderLedger(tmp_path / "orders").events())


def test_inline_currency_can_identify_a_quote_without_a_separate_indicator(tmp_path, attended):
    page = page_for()
    del page.state["elements"][S["currency"]]
    result, _ = checkout(tmp_path, page, approval=None, clicks=False)
    assert result.supplement_quote.due == pay.parse_approval("USD 5.00") and not page.clicks


@pytest.mark.parametrize("clicks", [False, True])
@pytest.mark.parametrize("key", ["order_total", "currency", "supplement_due"])
@pytest.mark.parametrize(
    "layout", ["responsive", "transparent", "aria-hidden", "zero-size", "duplicate"]
)
def test_final_review_reads_the_displayed_field_after_approval(
    tmp_path,
    attended,
    offline_cart_page,  # noqa: F811
    key,
    layout,
    clicks,
):
    page = page_for()
    answers = Answers(typed_total="USD 5.25")

    def ask(prompt):
        if prompt.startswith("To approve"):
            _display_field(offline_cart_page, page, key, layout)
        return answers(prompt)

    if layout == "responsive":
        result, _ = checkout(tmp_path, page, approval=pay.Approval(), clicks=clicks, answers=ask)
        assert result.state == ("ordered" if clicks else "rehearsed")
        assert page.clicks.count(S["pay_button"]) == int(clicks)
    else:
        with pytest.raises(pay.CheckoutAbort) as error:
            checkout(tmp_path, page, approval=pay.Approval(), clicks=clicks, answers=ask)
        assert error.value.step == key
        assert S["pay_button"] not in page.clicks and not list(
            OrderLedger(tmp_path / "orders").events()
        )


@pytest.mark.parametrize(
    "key", ["order_confirmed", "order_number", "charged_total", "confirmed_supplement"]
)
@pytest.mark.parametrize("layout", ["responsive", "loading", "duplicate"])
def test_confirmation_requires_one_displayed_field(
    tmp_path,
    attended,
    offline_cart_page,  # noqa: F811
    key,
    layout,
):
    page = page_for()
    _display_field(offline_cart_page, page, key, layout)
    if layout == "responsive":
        assert checkout(tmp_path, page)[0].state == "ordered"
        state = "ordered"
    else:
        with pytest.raises(pay.PaymentUnconfirmed) as error:
            checkout(tmp_path, page)
        assert error.value.step == "confirmation"
        state = "payment-unconfirmed"
    assert page.clicks.count(S["pay_button"]) == 1
    events = OrderLedger(tmp_path / "orders").events()
    assert [e["event"] for e in events] == ["payment-attempted", state]


def test_unattended_public_entry_refuses_before_reading_bundle(capsys):
    assert (
        kct(
            [
                "submit-jlcpcb",
                "missing",
                "--board",
                "b",
                "--schematic",
                "s",
                "-o",
                "out",
                "--website",
                "--checkout",
                "--supplement-line",
                LINE.reference,
            ]
        )
        == 2
    )
    assert "interactive terminal" in capsys.readouterr().err


def test_supplement_steps_still_need_confirmation_if_pcb_selectors_are_verified(
    tmp_path, attended, monkeypatch
):
    monkeypatch.setattr(pay, "CHECKOUT_SELECTORS_VERIFIED", True)
    page = page_for()
    with pytest.raises(pay.CheckoutAbort, match="stopped by the operator"):
        checkout(tmp_path, page, answers=Answers(unverified="no"))
    assert not page.clicks
    assert checkout(tmp_path, page, clicks=False)[0].as_dict()["selectors_verified"] is False


def test_interrupted_confirmation_remains_bound_to_line_across_manual_recovery(tmp_path, attended):
    from kicad_tools.manufacturers.jlc_ledger import clear_unconfirmed

    def disconnect():
        raise EOFError

    page = page_for()
    with pytest.raises(pay.PaymentUnconfirmed, match="Check your JLCPCB account"):
        checkout(tmp_path, page, answers=Answers(on_step={"confirmation": disconnect}))
    ledger = OrderLedger(tmp_path / "orders")
    assert ledger.plan_status(LINE.payment_key).state == "unresolved"
    assert not clear_unconfirmed(ledger, "a" * 64, lambda _: "not charged")
    assert not clear_unconfirmed(ledger, LINE.payment_key, lambda _: "unsure")
    assert clear_unconfirmed(ledger, LINE.payment_key, lambda _: "not charged")
    assert ledger.plan_status(LINE.payment_key).state == "not-ordered"


def test_same_second_receipts_for_one_supplement_are_separate(tmp_path, monkeypatch):
    from kicad_tools.manufacturers import jlc_ledger

    monkeypatch.setattr(jlc_ledger, "default_ledger_dir", lambda: tmp_path / "orders")
    first = cmd._checkout_run_dir(LINE.payment_key, unique=True)
    second = cmd._checkout_run_dir(LINE.payment_key, unique=True)
    assert first != second
    assert all(path.stat().st_mode & 0o077 == 0 for path in (first, second))


@pytest.mark.parametrize("url", ["http://jlcpcb.com/cart", "https://jlcpcb.com:8443/cart"])
def test_supplement_accepts_only_the_secure_factory_origin(tmp_path, attended, url):
    page = page_for()
    page.url = url
    with pytest.raises(pay.CheckoutAbort, match="allowed hosts"):
        checkout(tmp_path, page)
    assert not page.clicks
