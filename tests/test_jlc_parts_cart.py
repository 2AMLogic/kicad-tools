"""Attended, exact-total-approved JLC Parts Cart purchase leg (issue #9093).

Every page here is SYNTHETIC (a fake in this file), not a recorded JLC page:
these tests prove the input derivation, approval, attended, card, ledger and
confirmation logic, not the live selectors. No test opens a network connection,
attaches to a browser, or can spend money: the real attended check refuses
under pytest (``PYTEST_CURRENT_TEST``), and every run below injects a fake page.
"""

from __future__ import annotations

import ast
import fcntl
import json
import logging
import os
import traceback
from pathlib import Path

import pytest

from kicad_tools.export.submission_workflow import StockLine, StockReport
from kicad_tools.manufacturers import jlc_parts_cart as cart
from kicad_tools.manufacturers import jlc_payment as pay
from kicad_tools.manufacturers.jlc_ledger import LedgerError, OrderLedger
from kicad_tools.manufacturers.jlc_site_driver import _PlaywrightPage
from tests.test_jlc_pcb_cart import offline_cart_page  # noqa: F401

P = cart.PARTS_SELECTORS
S = pay.CHECKOUT_SELECTORS
PLAN = "1" * 64
OTHER = "2" * 64
CARD_NUMBER = "4111111111111111"
CARD_NAME = "SENTINEL-9093 CARDHOLDER"
CARD_CVC = "987"
PARTS = "https://jlcpcb.com/parts"
CART = "https://cart.jlcpcb.com/shoppingCart"
CHECKOUT = "https://jlcpcb.com/user-center/checkout"
CONFIRMED = "https://jlcpcb.com/user-center/order/success"
CARD_FIELDS = (S["card_name"], S["card_number"], S["card_expiry"], S["card_cvc"])

TWO_LINES = (
    cart.PartLine("C123", 20, 0, 5, "short"),
    cart.PartLine("C456", 10, 1, 0, "short"),
)

# --- fakes -----------------------------------------------------------------


class FakePartsPage:
    """Synthetic parts site: search -> result -> quantity -> add -> cart -> checkout.

    ``screenshot`` dumps the full state, filled values included, so a screenshot
    taken with card data in the page is caught by the leak scan.
    """

    def __init__(
        self,
        *,
        subtotal="$45.60",
        total="$45.60",
        charged="$45.60",
        after_pay="confirm",
        total_after_quote=None,
        fill_error=False,
        wrong_part="",
        extra_cart_lines=0,
    ):
        self.url = PARTS
        self.log: list[tuple] = []
        self.filled: dict[str, str] = {}
        self.search = ""
        self.result = ""
        self.quantity = ""
        self.added: dict[str, int] = {}
        self.extra_cart_lines = extra_cart_lines
        self.wrong_part = wrong_part
        self.subtotal = subtotal
        self.total = total
        self.charged = charged
        self.after_pay = after_pay
        self.total_after_quote = total_after_quote
        self.fill_error = fill_error  # only the card fields refuse, as in the PCB leg's fake
        self.total_reads = 0

    def exists(self, sel):
        if sel == P["part_result"]:
            return self.url == PARTS and self.result != ""
        if sel == S["order_confirmed"] and self.after_pay == "no-marker":
            return False
        on = {
            PARTS: (
                P["part_search"],
                P["part_search_button"],
                P["part_quantity"],
                P["add_to_cart"],
                P["view_cart"],
            ),
            CART: (
                P["view_cart"],
                P["cart_lines"],
                P["cart_subtotal"],
                S["currency"],
                S["checkout_button"],
            ),
            CHECKOUT: (
                S["cart_items"],
                S["saved_payment_method"],
                *CARD_FIELDS,
                S["order_total"],
                S["currency"],
                S["pay_button"],
            ),
            CONFIRMED: (S["order_confirmed"], S["order_number"], S["charged_total"], S["currency"]),
        }[self.url]
        return sel in on

    def cart_text_rows(self, sel):
        return self.options(sel)

    def options(self, sel):
        lines = [f"{code} x{qty}" for code, qty in self.added.items()]
        return lines + ["stray x1"] * self.extra_cart_lines

    def select(self, sel, value):  # pragma: no cover - not used by this leg
        raise AssertionError("the parts leg never selects")

    def value(self, sel):
        if sel == P["part_quantity"]:
            return self.quantity
        if sel == S["saved_payment_method"]:
            return "Visa ending 0000"
        return ""

    def visible_input_value(self, sel):
        return self.value(sel)

    def text(self, sel):
        if sel == S["order_total"]:
            self.total_reads += 1
            if self.total_after_quote and self.total_reads > 1:
                return self.total_after_quote
        return {
            P["part_result"]: self.result,
            P["cart_subtotal"]: self.subtotal,
            S["order_total"]: self.total,
            S["charged_total"]: self.charged,
            S["currency"]: "USD",
            S["order_number"]: "Y2-7654321B",
        }[sel]

    def click(self, sel):
        self.log.append(("click", sel))
        if sel == P["part_search_button"]:
            self.result = self.wrong_part or self.search
        elif sel == P["add_to_cart"]:
            self.added[self.result] = int(self.quantity or 1)
            self.quantity = ""
        elif sel == P["view_cart"]:
            self.url = CART
        elif sel == S["checkout_button"]:
            self.url = CHECKOUT
        elif sel == S["pay_button"]:
            if self.after_pay == "raise":
                raise TimeoutError("navigation timeout")
            if self.after_pay == "raise-after-navigate":
                self.url = CONFIRMED  # the payment went through, then the wait timed out
                raise TimeoutError("navigation timeout")
            if self.after_pay == "redirect":
                self.url = "https://jlcpcb.com/quote"
            elif self.after_pay == "stay":
                pass
            else:
                self.url = CONFIRMED

    def fill(self, sel, value):
        if self.fill_error and sel in CARD_FIELDS:
            raise RuntimeError(f"element not editable while typing {value!r}")
        self.log.append(("fill", sel))
        self.filled[sel] = value
        if sel == P["part_search"]:
            self.search = value
        elif sel == P["part_quantity"]:
            self.quantity = value

    def set_file(self, sel, path):  # pragma: no cover
        raise AssertionError("the parts leg never uploads")

    def wait_settled(self):
        self.log.append(("settle",))

    def screenshot(self, path):
        path.write_text(json.dumps({"url": self.url, "filled": self.filled}))

    @property
    def clicks(self):
        return [entry[1] for entry in self.log if entry[0] == "click"]

    @property
    def fills(self):
        return [entry[1] for entry in self.log if entry[0] == "fill"]

    @property
    def actions(self):
        return [entry for entry in self.log if entry[0] != "settle"]


class Answers:
    """Scripted operator: answers 'y' to unverified-step prompts by default."""

    def __init__(self, typed_total=None, start="parts", unverified="y", cvc="done", on_step=None):
        self.on_step = on_step or {}
        self.prompts: list[str] = []
        self.typed_total = typed_total
        self.start = start
        self.unverified = unverified
        self.cvc = cvc

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if prompt.startswith("Attended parts purchase"):
            return self.start
        if prompt.startswith("[unverified step"):
            step = prompt.split("]")[0].removeprefix("[unverified step: ")
            if step in self.on_step:
                return self.on_step[step]()
            return self.unverified
        if prompt.startswith("To approve"):
            return self.typed_total or ""
        if prompt.startswith("Type the security code"):
            return self.cvc
        raise AssertionError(f"unexpected prompt {prompt!r}")


def _run(tmp_path, page, *, lines=TWO_LINES, approval="USD 45.60", pay_=True, answers=None, **kw):
    said: list[str] = []
    ledger = kw.pop("ledger", None) or OrderLedger(tmp_path / "ledger")
    result = cart.run_parts_purchase(
        page,
        lines=lines,
        plan_sha256=PLAN,
        approval=pay.Approval(pay.parse_approval(approval) if approval else None),
        ledger=ledger,
        ask=answers or Answers(),
        say=said.append,
        shots_dir=tmp_path / "out" / "site-screenshots",
        pay=pay_,
        sleep=lambda s: None,
        **kw,
    )
    return result, ledger, said


def _write_card(directory: Path, mode=0o600, cvc=CARD_CVC) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "card.env"
    path.write_text(
        f"KCT_CARD_NAME={CARD_NAME}\nKCT_CARD_NUMBER={CARD_NUMBER}\n"
        f"KCT_CARD_EXPIRY=12/30\nKCT_CARD_CVC={cvc}\n"
    )
    os.chmod(path, mode)
    return path


def _scan(root: Path, needles, exclude: Path):
    hits = []
    for p in root.rglob("*"):
        if p.is_file() and p != exclude:
            data = p.read_bytes()
            hits += [f"{p}: {n}" for n in needles if n.encode() in data]
    return hits


SHORT = StockReport(
    (
        StockLine("C123", 20, 5, "short"),
        StockLine("C456", 10, 0, "short"),
        StockLine("C789", 10, 500, "ok"),
        StockLine("C111", 4, None, "unknown"),
        StockLine("C222", 2, 0, "covered"),
    )
)

#: Every unverified step in order, with the page actions it owns. A stop at a
#: step means its actions and every later one never happened.
STEPS = [
    ("search-C123", [("fill", P["part_search"]), ("click", P["part_search_button"])]),
    ("part-C123", []),
    ("quantity-C123", [("fill", P["part_quantity"])]),
    ("add-C123", [("click", P["add_to_cart"])]),
    ("search-C456", [("fill", P["part_search"]), ("click", P["part_search_button"])]),
    ("part-C456", []),
    ("quantity-C456", [("fill", P["part_quantity"])]),
    ("add-C456", [("click", P["add_to_cart"])]),
    ("view-cart", [("click", P["view_cart"])]),
    ("parts-cart", []),
    ("open-checkout", [("click", S["checkout_button"])]),
    ("cart-lines", []),
    ("payment-method", [("click", S["saved_payment_method"])]),
    ("read-total", []),
    ("pay", [("click", S["pay_button"])]),
]
STEP_NAMES = [name for name, _ in STEPS]

#: Tests that exercise the REAL attended check (everything else replaces it).
_REAL_ATTENDED = {
    "test_real_attended_check_refuses_under_the_test_suite",
    "test_run_parts_purchase_checks_attended_before_touching_anything",
    "test_run_parts_purchase_has_no_parameter_to_skip_the_attended_check",
}


@pytest.fixture(autouse=True)
def _attended_seam(request, monkeypatch):
    """Test-only seam shared with the PCB leg: one check, replaced in one place."""
    if request.node.originalname not in _REAL_ATTENDED:
        monkeypatch.setattr(pay, "require_attended_checkout", lambda: None)


@pytest.fixture
def card_dir(tmp_path):
    if pay._inside_git_repo(tmp_path / "x") is not None:
        pytest.skip("tmp_path is inside a git repository on this host")
    return tmp_path / "secrets"


# --- input: which lines, at what quantity ------------------------------------


def test_short_lines_only_become_cart_lines_at_need_plus_attrition():
    lines = cart.lines_to_buy(SHORT, attrition_pct=10)
    assert [(line.catalog_id, line.need, line.attrition, line.quantity) for line in lines] == [
        ("C123", 20, 2, 22),
        ("C456", 10, 1, 11),
    ]
    assert [line.status for line in lines] == ["short", "short"]


def test_attrition_rounds_up_and_defaults_to_nothing():
    zero = cart.lines_to_buy(SHORT)
    assert [line.quantity for line in zero] == [20, 10]  # never more than needed by default
    assert cart.buy_quantity(21, 5) == (2, 23)  # 1.05 rounds up to 2
    assert cart.buy_quantity(10, 100) == (10, 20)
    assert cart.buy_quantity(10, 0) == (0, 10)


@pytest.mark.parametrize("value", [-1, 101, 1000, 2.5, True, "10", None])
def test_attrition_outside_0_to_100_percent_is_refused(value):
    with pytest.raises(pay.CheckoutAbort) as exc:
        cart.lines_to_buy(SHORT, attrition_pct=value)
    assert exc.value.step == "attrition"


def test_explicit_list_buys_the_named_lines_and_only_those():
    lines = cart.lines_to_buy(SHORT, explicit=("C456", "C789"), attrition_pct=10)
    assert [(line.catalog_id, line.quantity, line.status) for line in lines] == [
        ("C456", 11, "short"),
        ("C789", 11, "ok"),  # named by the operator although the gate says it is in stock
    ]


def test_unknown_catalog_id_is_refused_by_name():
    with pytest.raises(pay.CheckoutAbort) as exc:
        cart.lines_to_buy(SHORT, explicit=("C999",))
    assert exc.value.step == "parts-list" and "C999" in exc.value.reason
    assert "not a BOM line" in exc.value.reason


def test_covered_lines_are_never_added_even_when_named():
    with pytest.raises(pay.CheckoutAbort) as exc:
        cart.lines_to_buy(SHORT, explicit=("C123", "C222"))
    assert exc.value.step == "parts-list" and "C222" in exc.value.reason
    assert "inventory-covered" in exc.value.reason


def test_explicit_list_never_adds_an_unnamed_short_line():
    lines = cart.lines_to_buy(SHORT, explicit=("C789",))
    assert [line.catalog_id for line in lines] == ["C789"]


def test_zero_short_lines_is_a_noop():
    passing = StockReport((StockLine("C123", 20, 500, "ok"), StockLine("C222", 2, 0, "covered")))
    assert cart.lines_to_buy(passing) == ()
    unknown_only = StockReport((StockLine("C111", 4, None, "unknown"),))
    assert cart.lines_to_buy(unknown_only) == ()  # unknown stock is not a reason to buy


@pytest.mark.parametrize(
    "text, expected",
    [("C123", ("C123",)), (" c123, C456,", ("C123", "C456")), ("C123,C123", ("C123",)), ("", ())],
)
def test_catalog_ids_are_normalised(text, expected):
    assert cart.parse_catalog_ids(text) == expected


@pytest.mark.parametrize("text", ["nope", "C", "123", "C12x", "C123 C456", "C123;C456"])
def test_a_list_that_is_not_lcsc_codes_is_refused(text):
    with pytest.raises(pay.CheckoutAbort) as exc:
        cart.parse_catalog_ids(text)
    assert exc.value.step == "parts-list"


# --- identity ---------------------------------------------------------------


def test_purchase_key_is_the_plan_and_the_lines():
    a = cart.purchase_key(PLAN, TWO_LINES)
    assert a == cart.purchase_key(PLAN, tuple(reversed(TWO_LINES)))
    assert a != cart.purchase_key(PLAN, TWO_LINES[:1])
    assert a != cart.purchase_key(OTHER, TWO_LINES)
    assert a != PLAN and len(a) == 64
    more = (TWO_LINES[0], cart.PartLine("C456", 10, 2, 0, "short"))
    assert a != cart.purchase_key(PLAN, more)  # another quantity is another purchase


# --- attended only ----------------------------------------------------------


def test_real_attended_check_refuses_under_the_test_suite():
    with pytest.raises(pay.CheckoutAbort) as exc:
        pay.require_attended_checkout()
    assert exc.value.step == "attended"


def test_run_parts_purchase_checks_attended_before_touching_anything(tmp_path):
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page)  # the real check, which refuses under pytest
    assert exc.value.step == "attended"
    assert page.log == []
    assert not (tmp_path / "out").exists()


def test_run_parts_purchase_has_no_parameter_to_skip_the_attended_check():
    import inspect

    assert "attended" not in inspect.signature(cart.run_parts_purchase).parameters


def test_operator_must_type_parts_to_start(tmp_path):
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort, match="did not start"):
        _run(
            tmp_path, page, answers=Answers(start="checkout")
        )  # the PCB leg's word is not this one
    assert page.log == []
    assert not (tmp_path / "out").exists()


# --- subtotal, approval, rehearsal ------------------------------------------


def test_matching_approval_pays_once_and_records_ordered(tmp_path):
    page = FakePartsPage()
    result, ledger, said = _run(tmp_path, page)
    assert result.state == "ordered"
    assert result.order_id == "Y2-7654321B" and result.charged_total == "USD 45.60"
    assert result.purchase_sha256 == cart.purchase_key(PLAN, TWO_LINES)
    assert page.clicks.count(S["pay_button"]) == 1
    assert page.added == {"C123": 20, "C456": 11}
    assert "Parts Cart subtotal: USD 45.60" in said
    events = [e["event"] for e in ledger.events()]
    assert events == ["payment-attempted", "ordered"]
    (ordered,) = [e for e in ledger.events() if e["event"] == "ordered"]
    assert ordered["kind"] == "parts_cart"
    assert ordered["plan_sha256"] == result.purchase_sha256 != PLAN
    assert ordered["for_plan_sha256"] == PLAN
    assert ordered["parts"] == [
        {"catalog_id": "C123", "quantity": 20},
        {"catalog_id": "C456", "quantity": 11},
    ]
    assert ordered["approved_total"] == ordered["charged_total"] == "USD 45.60"
    assert ordered["driver_version"] == cart.PARTS_CART_VERSION


@pytest.mark.parametrize("approval", ["USD 45.59", "USD 45.61", "EUR 45.60", "USD 4.560", "45.60"])
def test_mismatched_or_malformed_approval_never_pays(tmp_path, approval):
    page = FakePartsPage()
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises((pay.CheckoutAbort, pay.MoneyError)) as exc:
        _run(tmp_path, page, approval=approval, ledger=ledger)
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()
    if isinstance(exc.value, pay.CheckoutAbort):
        assert exc.value.step == "approval"
        assert "USD 45.60" in exc.value.reason and approval in exc.value.reason


@pytest.mark.parametrize("typed", ["y", "", "yes", "45.60"])
def test_auto_requires_typing_the_exact_total(tmp_path, typed):
    page = FakePartsPage()
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, approval=None, answers=Answers(typed_total=typed), ledger=ledger)
    assert exc.value.step == "approval"
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort, match="does not match"):
        _run(tmp_path, page, approval=None, answers=Answers(typed_total="USD 45.00"))
    assert S["pay_button"] not in page.clicks


def test_terms_are_in_the_approval_prompt(tmp_path):
    page = FakePartsPage()
    answers = Answers(typed_total="USD 45.60")
    result, _, said = _run(tmp_path, page, approval=None, answers=answers)
    assert result.state == "ordered"
    (prompt,) = [p for p in answers.prompts if p.startswith("To approve")]
    assert "cannot be cancelled" in prompt and "in-stock" in prompt
    assert "global-sourcing" in prompt and "USD 45.60" in prompt


def test_terms_are_shown_with_an_up_front_approval_too(tmp_path):
    _, _, said = _run(tmp_path, FakePartsPage())  # --approve-total: there is no prompt
    assert any("cannot be cancelled" in line and "global-sourcing" in line for line in said)


def test_subtotal_is_shown_then_a_rehearsal_stops_before_the_pay_button(tmp_path):
    page = FakePartsPage()
    result, ledger, said = _run(tmp_path, page, pay_=False)
    assert result.state == "rehearsed" and result.order_id == ""
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()
    assert "Parts Cart subtotal: USD 45.60" in said
    assert any("REHEARSAL" in line for line in said)


def test_each_line_is_shown_with_its_need_attrition_and_quantity(tmp_path):
    page = FakePartsPage()
    _, _, said = _run(tmp_path, page)
    assert any(
        "C123" in line and "need 20" in line and "attrition 0" in line and "buy 20" in line
        for line in said
    )
    assert any(
        "C456" in line and "need 10" in line and "attrition 1" in line and "buy 11" in line
        for line in said
    )
    assert any("stock 5" in line for line in said)
    assert page.added["C456"] == 11


def test_final_total_differing_from_the_subtotal_aborts(tmp_path):
    """The approval is compared with the payment step, not the cart subtotal."""
    page = FakePartsPage(subtotal="$45.60", total="$47.10")
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "approval" and "USD 47.10" in exc.value.reason
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()


def test_total_changed_between_quote_and_payment_aborts(tmp_path):
    page = FakePartsPage(total_after_quote="$47.10")
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "re-check-total"
    assert "USD 47.10" in exc.value.reason and "USD 45.60" in exc.value.reason
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()


def test_unreadable_subtotal_aborts_before_the_checkout(tmp_path):
    page = FakePartsPage(subtotal="see cart")
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "cart_subtotal"
    assert S["checkout_button"] not in page.clicks
    assert S["pay_button"] not in page.clicks


def test_quantity_that_does_not_read_back_aborts_before_adding(tmp_path):
    page = FakePartsPage()
    original = page.fill

    def fill(sel, value):
        original(sel, value)
        if sel == P["part_quantity"]:
            page.quantity = "1"

    page.fill = fill
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "quantity-C123"
    assert "'1'" in exc.value.reason and "20" in exc.value.reason
    assert P["add_to_cart"] not in page.clicks
    assert S["pay_button"] not in page.clicks


@pytest.mark.parametrize("selector", [P["cart_lines"], S["cart_items"]])
def test_unreadable_factory_rows_stop_before_a_parts_payment(tmp_path, selector):
    page = FakePartsPage()
    readable_rows = page.cart_text_rows

    def ambiguous_rows(key):
        return [] if key == selector else readable_rows(key)

    page.cart_text_rows = ambiguous_rows
    with pytest.raises(pay.CheckoutAbort):
        _run(tmp_path, page, pay_=False)
    assert S["pay_button"] not in page.clicks
    assert not list(OrderLedger(tmp_path / "ledger").events())


@pytest.mark.parametrize("pay_now", [False, True])
def test_final_parts_row_read_precedes_the_last_total_check(tmp_path, pay_now):
    page = FakePartsPage()
    original_rows = page.cart_text_rows
    reads = 0

    def update_fee_after_final_rows(selector):
        nonlocal reads
        rows = original_rows(selector)
        if selector == S["cart_items"]:
            reads += 1
            if reads == 2:
                page.total = "USD 45.61"
        return rows

    page.cart_text_rows = update_fee_after_final_rows
    with pytest.raises(pay.CheckoutAbort, match="45.61") as stopped:
        _run(tmp_path, page, pay_=pay_now)
    assert stopped.value.step == "re-check-total"
    assert S["pay_button"] not in page.clicks
    assert not list(OrderLedger(tmp_path / "ledger").events())


def test_search_result_that_is_another_part_aborts_before_adding(tmp_path):
    page = FakePartsPage(wrong_part="C1234")
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "part-C123"
    assert "C1234" in exc.value.reason and "C123" in exc.value.reason
    assert P["add_to_cart"] not in page.clicks
    assert S["pay_button"] not in page.clicks


def test_parts_adapter_without_a_visible_quantity_reader_stops_before_add(tmp_path, monkeypatch):
    monkeypatch.delattr(FakePartsPage, "visible_input_value")
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, pay_=False)
    assert exc.value.step == "quantity-C123"
    assert page.value(P["part_quantity"]) == "20"
    assert P["add_to_cart"] not in page.clicks and S["pay_button"] not in page.clicks
    assert not list(OrderLedger(tmp_path / "ledger").events())


@pytest.mark.parametrize(
    "code, shown, ok",
    [
        ("C123", "C123", True),
        ("C123", "C123 10k 0402", True),
        ("C123", "LCSC(C123) 10k", True),
        ("C123", "c123", True),
        ("C123", "C123 (LCSC C123)", True),
        ("C123", "C123 / C456", False),
        ("C123", "C123A", False),
        ("C123", "ABC123", False),
        ("C123", "C1234", False),
        ("C123", "C12", False),
        ("C123", "Thank you!", False),
    ],
)
def test_part_result_must_name_the_exact_code(code, shown, ok):
    assert cart.result_names_part(code, shown) is ok


@pytest.mark.parametrize(
    "results,should_add",
    [
        ('<span data-kct="part-result">C123</span>', True),
        (
            '<span data-kct="part-result" hidden>Loading</span>'
            '<span data-kct="part-result">C123</span>',
            True,
        ),
        ('<span data-kct="part-result" hidden>C123</span>', False),
        (
            '<span data-kct="part-result" hidden>C123</span>'
            '<span data-kct="part-result">C456</span>',
            False,
        ),
        (
            '<span data-kct="part-result">C123</span><span data-kct="part-result">C456</span>',
            False,
        ),
    ],
)
def test_only_the_visible_search_result_can_be_added(
    tmp_path,
    offline_cart_page,  # noqa: F811
    results,
    should_add,
):
    class LocalPartsPage(_PlaywrightPage):
        @property
        def url(self):
            return PARTS

    offline_cart_page.set_content(
        '<input data-kct="part-search"><button data-kct="part-search-button">Search</button>'
        + results
        + '<input data-kct="part-quantity">'
        '<button data-kct="add-to-cart" onclick="this.dataset.clicked=1">Add</button>'
    )
    page = LocalPartsPage(offline_cart_page)
    run = pay.StepRun(
        page,
        tmp_path,
        lambda _: "y",
        lambda _: None,
        lambda _: None,
        selectors=P,
        prefixes=cart.PARTS_PATH_PREFIXES,
    )
    if should_add:
        cart._add_part(run, page, TWO_LINES[0])
    else:
        with pytest.raises(pay.CheckoutAbort):
            cart._add_part(run, page, TWO_LINES[0])
    clicked = offline_cart_page.locator(P["add_to_cart"]).get_attribute("data-clicked")
    assert (clicked == "1") is should_add


def test_stray_cart_line_aborts_before_paying(tmp_path):
    page = FakePartsPage(extra_cart_lines=1)
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "parts-cart"
    assert "3 line" in exc.value.reason and "expected 2" in exc.value.reason
    assert S["checkout_button"] not in page.clicks
    assert S["pay_button"] not in page.clicks


@pytest.mark.parametrize(
    "rows",
    [
        ["C999 x20", "C456 x11"],  # wrong identity
        ["C123 x7", "C456 x11"],  # wrong quantity
        ["C123 x11", "C456 x20"],  # same codes and quantities, paired differently
        ["C123 x20", "C123 x20"],  # repeated row masks the missing code
        ["C123 x20 or C999 x1", "C456 x11"],  # ambiguous
        ["C123", "C456 x11"],  # quantity missing
        ["C123 x20.5", "C456 x11"],
    ],
)
@pytest.mark.parametrize(
    "selector,stop", [(P["cart_lines"], "parts-cart"), (S["cart_items"], "cart-lines")]
)
def test_cart_must_match_each_frozen_part_and_quantity(tmp_path, monkeypatch, rows, selector, stop):
    page = FakePartsPage()
    original = page.options
    monkeypatch.setattr(page, "options", lambda key: rows if key == selector else original(key))
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger, pay_=False)
    assert exc.value.step == stop
    assert S["saved_payment_method"] not in page.clicks
    assert S["pay_button"] not in page.clicks
    assert not list(ledger.events())


def test_same_parts_rows_may_be_presented_in_another_order(tmp_path, monkeypatch):
    page = FakePartsPage()
    monkeypatch.setattr(page, "options", lambda key: ["C456 × 11", "C123 x20"])
    result, _, _ = _run(tmp_path, page, pay_=False)
    assert result.state == "rehearsed"


@pytest.mark.parametrize("pay_click_enabled", [False, True])
@pytest.mark.parametrize("changed", ["C999 x20", "C123 x7", "unreadable"])
def test_changed_parts_rows_after_approval_stop_before_the_journal_or_click(
    tmp_path, monkeypatch, pay_click_enabled, changed
):
    page = FakePartsPage()
    original = page.options
    answers = Answers()
    approved = False

    def ask(prompt):
        nonlocal approved
        if prompt.startswith("To approve"):
            approved = True
            return "USD 45.60"
        return answers(prompt)

    def options(key):
        if key == S["cart_items"] and approved:
            if changed == "unreadable":
                raise RuntimeError("fixture page stopped exposing the cart")
            return [changed, "C456 x11"]
        return original(key)

    monkeypatch.setattr(page, "options", options)
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger, pay_=pay_click_enabled, approval=None, answers=ask)
    assert approved and exc.value.step == "cart-lines"
    assert S["pay_button"] not in page.clicks
    assert not list(ledger.events())


# --- unverified selectors: stop at every step -------------------------------


def test_selectors_are_unverified_and_every_step_asks_first(tmp_path):
    assert cart.PARTS_SELECTORS_VERIFIED is False
    answers = Answers()
    _run(tmp_path, FakePartsPage(), answers=answers)
    asked = [p.split("]")[0] for p in answers.prompts if p.startswith("[unverified")]
    assert asked == [f"[unverified step: {name}" for name in [*STEP_NAMES, "confirmation"]]


@pytest.mark.parametrize("stop_at", STEP_NAMES)
def test_operator_no_at_any_unverified_step_stops_before_that_step(tmp_path, stop_at):
    page = FakePartsPage()
    ledger = OrderLedger(tmp_path / "ledger")
    before = STEP_NAMES.index(stop_at)
    answers = Answers(on_step={stop_at: lambda: "n"})
    with pytest.raises(pay.CheckoutAbort, match="unverified step") as exc:
        _run(tmp_path, page, ledger=ledger, answers=answers)
    assert exc.value.step == stop_at
    expected = [action for _, actions in STEPS[:before] for action in actions]
    assert page.actions == expected  # every earlier step once, this one and later ones never
    assert page.log.count(("settle",)) == before
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()


def test_operator_no_at_the_first_step_touches_nothing(tmp_path):
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort, match="unverified step"):
        _run(tmp_path, page, answers=Answers(unverified="n"))
    assert page.log == []


def test_each_unverified_prompt_says_what_to_look_at(tmp_path):
    page = FakePartsPage()
    answers = Answers()
    _run(tmp_path, page, answers=answers)
    prompts = {
        p.split("]")[0].removeprefix("[unverified step: "): p
        for p in answers.prompts
        if p.startswith("[")
    }
    assert "Add to cart adds 11 of C456" in prompts["add-C456"]
    assert "Part C123 is the result" in prompts["part-C123"]
    assert "exactly the parts and quantities above" in prompts["parts-cart"]
    assert "JLC shows a completed payment: order Y2-7654321B" in prompts["confirmation"]
    assert all("Type 'y' to continue, anything else stops" in prompts[name] for name in STEP_NAMES)


# --- card data --------------------------------------------------------------


def test_card_data_never_reaches_any_artifact_log_or_output(
    tmp_path, card_dir, caplog, capsys, monkeypatch
):
    """Redaction scan over the parts leg: files, stdout/stderr, log records, after a
    paid run AND after failures."""
    caplog.set_level(logging.DEBUG)
    path = _write_card(card_dir)
    needles = (CARD_NUMBER, "4111 1111", CARD_NAME, f"CVC={CARD_CVC}")
    monkeypatch.setenv("KCT_TEST_SENTINEL", "x")
    page = FakePartsPage()
    result, ledger, said = _run(tmp_path, page, card_file=path)
    assert result.state == "ordered" and result.payment_method == "card-file"
    assert page.filled[S["card_number"]] == CARD_NUMBER  # it did reach the fab's form
    assert (
        page.filled[P["part_search"]] == "C456"
    )  # the search box got the code, never a card value
    (tmp_path / "out" / "parts-cart-receipt.json").write_text(json.dumps(result.as_dict()))
    failures = []
    for variant in ("redirect", "no-marker", "raise"):
        with pytest.raises(pay.PaymentUnconfirmed) as exc:
            _run(
                tmp_path,
                FakePartsPage(after_pay=variant),
                card_file=path,
                ledger=OrderLedger(tmp_path / f"ledger-{variant}"),
            )
        failures.append("".join(traceback.format_exception(exc.value)))
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(
            tmp_path,
            FakePartsPage(fill_error=True),
            card_file=path,
            ledger=OrderLedger(tmp_path / "ledger-fill"),
        )
    failures.append("".join(traceback.format_exception(exc.value)))
    assert "details withheld" in failures[-1]
    assert exc.value.__context__ is None and exc.value.__cause__ is None
    cap = capsys.readouterr()
    text = cap.out + cap.err + "\n".join(said) + caplog.text + "\n".join(failures)
    assert [n for n in needles if n in text] == []
    assert _scan(tmp_path, needles, exclude=path) == []
    assert all(CARD_NUMBER not in v for k, v in os.environ.items())
    # no screenshot is taken once card data is in the page
    shots = sorted(p.name for p in (tmp_path / "out" / "site-screenshots").iterdir())
    assert not any("confirmation" in s or "unconfirmed" in s for s in shots)


def test_card_is_read_only_at_the_fill_step(tmp_path, card_dir, monkeypatch):
    path = _write_card(card_dir)
    calls = []
    real = pay.load_card
    monkeypatch.setattr(pay, "load_card", lambda p, **k: calls.append(p) or real(p, **k))
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort):
        _run(tmp_path, page, answers=Answers(unverified="n"), card_file=path)
    assert calls == []
    _run(tmp_path, FakePartsPage(), card_file=path)
    assert calls == [path]


def test_empty_cvc_waits_for_the_operator(tmp_path, card_dir):
    path = _write_card(card_dir, cvc="")
    page = FakePartsPage()
    answers = Answers()
    result, _, _ = _run(tmp_path, page, card_file=path, answers=answers)
    assert S["card_cvc"] not in page.filled
    assert any(p.startswith("Type the security code") for p in answers.prompts)
    assert result.state == "ordered"


def test_saved_method_is_the_default_and_types_nothing(tmp_path):
    page = FakePartsPage()
    result, _, _ = _run(tmp_path, page)
    assert result.payment_method == "saved"
    assert set(page.filled) == {P["part_search"], P["part_quantity"]}


# --- ordered only from a confirmation page ----------------------------------


@pytest.mark.parametrize(
    "variant", ["redirect", "no-marker", "raise", "raise-after-navigate", "stay"]
)
def test_no_confirmation_page_records_unconfirmed_not_ordered(tmp_path, variant):
    page = FakePartsPage(after_pay=variant)
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert "NOT recorded as ordered" in exc.value.reason
    assert "Check your JLCPCB account" in exc.value.reason
    assert page.clicks.count(S["pay_button"]) == 1  # never retried
    events = [e["event"] for e in ledger.events()]
    assert events == ["payment-attempted", "payment-unconfirmed"]
    assert {e["kind"] for e in ledger.events()} == {"parts_cart"}
    assert ledger.plan_status(cart.purchase_key(PLAN, TWO_LINES)).state == "unresolved"


def test_charged_total_differing_from_approval_is_unconfirmed(tmp_path):
    page = FakePartsPage(charged="$50.00")
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed, match="USD 50.00"):
        _run(tmp_path, page, ledger=ledger)
    assert ledger.plan_status(cart.purchase_key(PLAN, TWO_LINES)).state == "unresolved"


def test_operator_must_confirm_the_confirmation_page(tmp_path):
    page = FakePartsPage()
    ledger = OrderLedger(tmp_path / "ledger")
    answers = Answers(on_step={"confirmation": lambda: "n"})
    with pytest.raises(pay.PaymentUnconfirmed, match="did not confirm"):
        _run(tmp_path, page, ledger=ledger, answers=answers)
    assert ledger.plan_status(cart.purchase_key(PLAN, TWO_LINES)).state == "unresolved"


def test_confirmation_on_a_foreign_host_is_never_ordered(tmp_path):
    page = FakePartsPage()
    original = page.click

    def click(sel):
        original(sel)
        if sel == S["pay_button"]:
            page.url = "https://evil.example/user-center/order/success"

    page.click = click
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed, match="not a confirmation page"):
        _run(tmp_path, page, ledger=ledger)
    assert [e["event"] for e in ledger.events()] == ["payment-attempted", "payment-unconfirmed"]


def test_malformed_order_number_is_unconfirmed(tmp_path):
    page = FakePartsPage()
    original = page.text

    def text(sel):
        return "Thank you!" if sel == S["order_number"] else original(sel)

    page.text = text
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed, match="order number"):
        _run(tmp_path, page, ledger=ledger)
    assert ledger.plan_status(cart.purchase_key(PLAN, TWO_LINES)).state == "unresolved"


# --- idempotence ------------------------------------------------------------


def test_rerun_for_the_same_plan_and_lines_never_readds_or_repays(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    _run(tmp_path, FakePartsPage(), ledger=ledger)
    page = FakePartsPage()
    answers = Answers()
    result, _, said = _run(tmp_path, page, ledger=ledger, answers=answers)
    assert result.state == "nothing-to-buy"
    assert page.log == [] and answers.prompts == []  # nothing searched, added, clicked or asked
    assert [e["event"] for e in ledger.events()] == ["payment-attempted", "ordered"]
    assert any(
        "C123" in line and "already ordered" in line and "Y2-7654321B" in line for line in said
    )
    assert any("--inventory-covered C123" in line for line in said)


def test_rerun_after_an_unconfirmed_attempt_stops_and_is_never_retried(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed):
        _run(tmp_path, FakePartsPage(after_pay="redirect"), ledger=ledger)
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "ledger" and "never confirmed" in exc.value.reason
    key = cart.purchase_key(PLAN, TWO_LINES)
    assert f"--clear-unconfirmed-payment {key}`" in exc.value.reason  # what to clear, uncut
    assert len(exc.value.reason) <= 400
    assert page.log == []
    assert [e["event"] for e in ledger.events()] == ["payment-attempted", "payment-unconfirmed"]


def test_a_part_already_ordered_for_this_plan_is_not_added_again(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    _run(tmp_path, FakePartsPage(), lines=TWO_LINES[:1], ledger=ledger)  # C123 bought first
    page = FakePartsPage()
    result, _, said = _run(tmp_path, page, lines=TWO_LINES, ledger=ledger)
    assert result.state == "ordered"
    assert page.added == {"C456": 11}  # C123 was never searched or added again
    assert page.fills.count(P["part_search"]) == 1 and page.filled[P["part_search"]] == "C456"
    assert any("C123" in line and "already ordered" in line for line in said)
    assert any("--inventory-covered C123" in line for line in said)
    (second,) = [
        e
        for e in ledger.events()
        if e["event"] == "ordered" and e["plan_sha256"] != cart.purchase_key(PLAN, TWO_LINES[:1])
    ]
    assert second["parts"] == [{"catalog_id": "C456", "quantity": 11}]


def test_unresolved_parts_attempt_for_this_plan_blocks_before_anything(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed):
        _run(tmp_path, FakePartsPage(after_pay="redirect"), lines=TWO_LINES[:1], ledger=ledger)
    page = FakePartsPage()  # another line list is still a purchase for the same plan
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, lines=TWO_LINES[1:], ledger=ledger)
    assert exc.value.step == "ledger" and "never confirmed" in exc.value.reason
    assert "--clear-unconfirmed-payment" in exc.value.reason
    assert page.log == []


def test_parts_purchase_and_pcb_checkout_never_block_each_other(tmp_path):
    from tests import test_jlc_payment as pcb_fixture

    ledger = OrderLedger(tmp_path / "ledger")
    _run(tmp_path, FakePartsPage(), ledger=ledger)
    assert ledger.plan_status(PLAN).state == "not-ordered"  # the PCB plan is untouched

    binding = pay.PcbCartBinding(PLAN, 10)
    pcb = pcb_fixture.FakeCheckoutPage(pcb_fixture._state(pcb=binding))
    done = pay.run_checkout(
        pcb,
        plan_sha256=PLAN,
        pcb_cart=binding,
        approval=pay.Approval(pay.parse_approval("USD 123.45")),
        ledger=ledger,
        ask=pcb_fixture.Answers(),
        say=lambda s: None,
        shots_dir=tmp_path / "pcb-shots",
        pay=True,
        sleep=lambda s: None,
    )
    assert done.state == "ordered" and done.order_id == "Y2-1234567A"
    assert ledger.plan_status(cart.purchase_key(PLAN, TWO_LINES)).state == "ordered"
    assert [e["kind"] for e in ledger.events()] == [
        "parts_cart",
        "parts_cart",
        "pcb-pcba",
        "pcb-pcba",
    ]


def test_cleared_by_operator_unblocks_the_parts_purchase(tmp_path):
    from kicad_tools.manufacturers.jlc_ledger import clear_unconfirmed

    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed):
        _run(tmp_path, FakePartsPage(after_pay="redirect"), ledger=ledger)
    key = cart.purchase_key(PLAN, TWO_LINES)
    assert clear_unconfirmed(ledger, key, lambda p: "not charged")
    assert _run(tmp_path, FakePartsPage(), ledger=ledger)[0].state == "ordered"


def test_ordered_parts_are_readable_as_inventory_covered(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    assert cart.covered_from_ledger(ledger, PLAN) == {}
    _run(tmp_path, FakePartsPage(), lines=TWO_LINES[:1], ledger=ledger)
    _run(tmp_path, FakePartsPage(), lines=TWO_LINES[1:], ledger=ledger)
    covered = cart.covered_from_ledger(ledger, PLAN)
    assert {code: order.order_id for code, order in covered.items()} == {
        "C123": "Y2-7654321B",
        "C456": "Y2-7654321B",
    }
    assert covered["C123"].parts == {"C123": 20}  # each order carries the lines of its purchase
    assert covered["C456"].parts == {"C456": 11}
    assert covered["C123"].charged_total == "USD 45.60"
    assert cart.covered_from_ledger(ledger, OTHER) == {}  # another plan: nothing


def test_unresolved_attempt_is_not_coverage(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    with pytest.raises(pay.PaymentUnconfirmed):
        _run(tmp_path, FakePartsPage(after_pay="redirect"), ledger=ledger)
    assert cart.covered_from_ledger(ledger, PLAN) == {}


def test_records_for_another_plan_or_another_kind_are_ignored(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    parts = [{"catalog_id": "C123", "quantity": 20}]
    ledger.append(
        "ordered",
        "k" * 64,
        kind="pcb-pcba",
        order_id="Y2-0000001A",
        for_plan_sha256=PLAN,
        parts=parts,
    )
    ledger.append(
        "ordered",
        "l" * 64,
        kind="parts_cart",
        order_id="Y2-0000002A",
        for_plan_sha256=OTHER,
        parts=parts,
    )
    assert cart.covered_from_ledger(ledger, PLAN) == {}
    history = cart.parts_history(ledger, PLAN)
    assert history.ordered == {} and history.unresolved == ""


def test_malformed_parts_record_fails_closed(tmp_path):
    """A ledger edited by hand after the purchase: an unreadable parts list may hide
    a bought line, so the leg refuses rather than risk buying it twice."""
    ledger = OrderLedger(tmp_path / "ledger")
    ledger.directory.mkdir(parents=True, mode=0o700)
    record = {
        "event": "ordered",
        "time": "2026-12-03T00:00:00Z",
        "plan_sha256": "k" * 64,
        "kind": "parts_cart",
        "order_id": "Y2-0000001A",
        "for_plan_sha256": PLAN,
        "parts": [{"catalog_id": "C123", "quantity": "20"}],
    }
    ledger.path.write_text(json.dumps(record, sort_keys=True) + "\n")
    os.chmod(ledger.path, 0o600)
    with pytest.raises(LedgerError, match="parts"):
        cart.parts_history(ledger, PLAN)
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger)
    assert exc.value.step == "ledger" and "parts" in exc.value.reason
    assert page.log == []


def test_an_ordered_parts_record_without_its_lines_fails_closed(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    ledger.directory.mkdir(parents=True, mode=0o700)
    for parts in (None, "C123 x20"):  # absent, or not a list
        record = {
            "event": "ordered",
            "time": "2026-12-03T00:00:00Z",
            "plan_sha256": "m" * 64,
            "kind": "parts_cart",
            "order_id": "Y2-0000003A",
            "for_plan_sha256": PLAN,
        }
        if parts is not None:
            record["parts"] = parts
        ledger.path.write_text(json.dumps(record, sort_keys=True) + "\n")
        os.chmod(ledger.path, 0o600)
        with pytest.raises(LedgerError, match="no parts record"):
            cart.parts_history(ledger, PLAN)


def test_ledger_error_stops_before_anything(tmp_path, monkeypatch):
    def boom(self):
        raise LedgerError("order ledger line 3 is not JSON")

    monkeypatch.setattr(OrderLedger, "events", boom)
    page = FakePartsPage()
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page)
    assert exc.value.step == "ledger" and "not JSON" in exc.value.reason
    assert page.log == []


# --- request scope ----------------------------------------------------------


def test_actions_are_paced_and_nothing_is_repeated(tmp_path):
    page = FakePartsPage()
    sleeps = []
    cart.run_parts_purchase(
        page,
        lines=TWO_LINES,
        plan_sha256=PLAN,
        approval=pay.Approval(pay.parse_approval("USD 45.60")),
        ledger=OrderLedger(tmp_path / "ledger"),
        ask=Answers(),
        say=lambda s: None,
        shots_dir=tmp_path / "shots",
        pay=True,
        sleep=sleeps.append,
    )
    assert page.clicks == [
        P["part_search_button"],
        P["add_to_cart"],
        P["part_search_button"],
        P["add_to_cart"],
        P["view_cart"],
        S["checkout_button"],
        S["saved_payment_method"],
        S["pay_button"],
    ]
    assert page.fills.count(P["part_quantity"]) == 2
    assert len(sleeps) >= len(STEPS) and all(s >= pay.HUMAN_PACE_S for s in sleeps)


@pytest.mark.parametrize(
    "url, why",
    [
        ("https://evil.example/parts", "allowed hosts"),
        ("https://evil.example/shoppingCart", "allowed hosts"),
        ("https://jlcpcb.com/api/parts", "robots.txt"),
        ("https://jlcpcb.com/smtOrder/downloadNoMatchBomList", "robots.txt"),
        ("https://cart.jlcpcb.com/shoppingCart/smtGood/downloadNoMatchBomList", "robots.txt"),
        ("https://jlcpcb.com/quote", "expected checkout path"),
    ],
)
def test_unexpected_page_aborts_before_anything(tmp_path, url, why):
    page = FakePartsPage()
    page.url = url
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page)
    assert why in exc.value.reason
    assert page.clicks == []


def test_url_is_checked_after_each_action(tmp_path):
    page = FakePartsPage()
    original = page.click

    def click(sel):
        original(sel)
        if sel == P["view_cart"]:
            page.url = "https://jlcpcb.com/api/cart"

    page.click = click
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page)
    assert exc.value.step == "view-cart" and "robots.txt" in exc.value.reason
    assert S["checkout_button"] not in page.clicks


def test_parts_module_has_no_http_client_or_navigation():
    tree = ast.parse(Path(cart.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {"requests", "httpx", "urllib3", "aiohttp", "http", "socket"}
    assert not any(isinstance(node, ast.While) for node in ast.walk(tree))  # no polling
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not attrs & {"goto", "request", "fetch", "urlopen", "evaluate", "reload"}


def test_parts_module_delegates_paying_to_the_shared_core():
    """Reuse, not a copy: the parts leg names no pay selector and writes no ledger event."""
    tree = ast.parse(Path(cart.__file__).read_text(encoding="utf-8"))
    keys = set()
    events = set()
    calls = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            calls.add(node.func.attr)
            if node.func.attr == "need" and node.args:
                keys.add(getattr(node.args[0], "value", None))
            if node.func.attr == "append" and node.args:
                events.add(getattr(node.args[0], "value", None))
    assert {"part_search", "add_to_cart", "view_cart", "cart_lines"} <= keys
    assert not keys & {"pay_button", "checkout_button", "order_confirmed", "order_number"}
    assert not events & {
        "payment-attempted",
        "ordered",
        "payment-unconfirmed",
        "cleared-by-operator",
    }
    assert {"pay_for_cart", "check_not_ordered", "require_attended_checkout"} <= calls


def test_the_pay_click_is_always_preceded_by_a_matching_approved_total_on_disk(tmp_path):
    """No code path reaches payment without the approval: the click happens only
    after ``payment-attempted`` (whose approved total equals the page total) is on disk."""
    ledger = OrderLedger(tmp_path / "ledger")
    page = FakePartsPage()
    original = page.click

    def click(sel):
        if sel == S["pay_button"]:
            (attempt,) = [e for e in ledger.events() if e["event"] == "payment-attempted"]
            assert attempt["approved_total"] == "USD 45.60" and attempt["kind"] == "parts_cart"
        original(sel)

    page.click = click
    assert _run(tmp_path, page, ledger=ledger)[0].state == "ordered"


def test_without_an_approval_object_there_is_no_click(tmp_path):
    page = FakePartsPage()
    with pytest.raises(
        AttributeError
    ):  # no Approval at all is a caller bug, and still pays nothing
        cart.run_parts_purchase(  # approval is a required keyword, so call without it
            page,
            lines=TWO_LINES,
            plan_sha256=PLAN,
            approval=None,
            ledger=OrderLedger(tmp_path / "ledger"),
            ask=Answers(typed_total="USD 45.60"),
            say=lambda s: None,
            shots_dir=tmp_path / "out",
            pay=True,
            sleep=lambda s: None,
        )
    assert S["pay_button"] not in page.clicks
    assert not list(tmp_path.rglob("jlc-orders.jsonl"))


def test_ledger_is_rechecked_under_the_lock_right_before_paying(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    key = cart.purchase_key(PLAN, TWO_LINES)

    def other_run_orders():
        OrderLedger(tmp_path / "ledger").append("ordered", key, order_id="Y2-9999999A")
        return "y"

    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(
            tmp_path,
            FakePartsPage(),
            ledger=ledger,
            answers=Answers(on_step={"pay": other_run_orders}),
        )
    assert exc.value.step == "ledger" and "already ordered" in exc.value.reason
    assert [e["event"] for e in ledger.events()] == ["ordered"]  # this run recorded nothing


@pytest.mark.parametrize("event", ["ordered", "payment-attempted", "payment-unconfirmed"])
def test_concurrent_subset_purchase_for_the_same_plan_blocks_a_second_attempt(tmp_path, event):
    ledger = OrderLedger(tmp_path / "ledger")
    page = FakePartsPage()
    subset = TWO_LINES[:1]
    prior_key = cart.purchase_key(PLAN, subset)

    def record_subset():
        ledger.append(
            event,
            prior_key,
            kind=cart.KIND,
            for_plan_sha256=PLAN,
            parts=[line.ledger_dict() for line in subset],
            approved_total="USD 1.00",
            **(
                {"order_id": "Y2-9999999A", "charged_total": "USD 1.00"}
                if event == "ordered"
                else {}
            ),
        )
        return "y"

    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page, ledger=ledger, answers=Answers(on_step={"pay": record_subset}))
    assert exc.value.step == "ledger"
    assert S["pay_button"] not in page.clicks
    assert [(entry["event"], entry["plan_sha256"]) for entry in ledger.events()] == [
        (event, prior_key)
    ]


def test_a_concurrent_run_holding_the_ledger_lock_stops_this_one(tmp_path):
    ledger = OrderLedger(tmp_path / "ledger")
    ledger.directory.mkdir(parents=True, mode=0o700)
    fd = os.open(ledger.directory / "jlc-orders.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        page = FakePartsPage()
        with pytest.raises(pay.CheckoutAbort) as exc:
            _run(tmp_path, page, ledger=ledger)
    finally:
        os.close(fd)
    assert "another kct checkout" in exc.value.reason and "nothing was paid" in exc.value.reason
    assert S["pay_button"] not in page.clicks
    assert not ledger.path.exists()


def test_attempt_record_is_fsynced_to_the_ledger_before_the_click(tmp_path, monkeypatch):
    ledger = OrderLedger(tmp_path / "ledger")
    page = FakePartsPage()
    order: list[str] = []
    real_fsync = os.fsync

    def fsync(fd):
        if os.fstat(fd).st_ino == ledger.path.stat().st_ino:
            order.append("fsync-ledger")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    original = page.click

    def click(sel):
        if sel == S["pay_button"]:
            order.append("pay-click")
        original(sel)

    page.click = click
    _run(tmp_path, page, ledger=ledger)
    assert order[:2] == ["fsync-ledger", "pay-click"]


def test_control_characters_in_page_text_never_reach_the_terminal(tmp_path):
    page = FakePartsPage(wrong_part="boom \x1b[2J\x1b]0;owned\x07 " + "x" * 2000)
    with pytest.raises(pay.CheckoutAbort) as exc:
        _run(tmp_path, page)
    text = str(exc.value) + exc.value.reason
    assert "\x1b" not in text and "\x07" not in text
    assert "owned" not in text
    assert len(exc.value.reason) <= 400


def test_result_as_dict_carries_ids_quantities_and_totals_only(tmp_path):
    result, _, _ = _run(tmp_path, FakePartsPage())
    payload = json.loads(json.dumps(result.as_dict()))
    assert CARD_NUMBER not in json.dumps(payload)
    assert payload["parts"] == [
        {
            "catalog_id": "C123",
            "need": 20,
            "attrition": 0,
            "quantity": 20,
            "stock": 5,
            "status": "short",
        },
        {
            "catalog_id": "C456",
            "need": 10,
            "attrition": 1,
            "quantity": 11,
            "stock": 0,
            "status": "short",
        },
    ]
    assert payload["selectors_verified"] is False
    assert payload["plan_sha256"] == PLAN and payload["purchase_sha256"] == result.purchase_sha256
