"""Attended, exact-total-approved JLC Parts Cart purchase leg (issue #9093).

The parts purchase leg of ``kct submit-jlcpcb``: it puts the lines the stock
gate reports short (or an explicit list) in the JLC Parts Cart, shows the
subtotal, and then stops or pays under the same rules as the PCB/PCBA checkout
leg of issue #8935. It is reached from exactly one place,
``kct submit-jlcpcb --website --checkout --buy-parts``, behind that leg's own
opt-in flags and attended check.

It owns none of the payment logic. The attended check, exact-total approval,
card handling, ledger lock, the single pay click and the confirmation
recognition all come from :mod:`kicad_tools.manufacturers.jlc_payment`
(:func:`~.jlc_payment.pay_for_cart`), so the six safety properties listed there
hold for this leg by construction. A test enforces that this module names no
pay selector and writes no ledger event of its own.

What this module adds:

* **Input.** :func:`lines_to_buy` turns the stock gate's report into the lines
  to buy: the ``short`` lines, or an explicit list of the plan's own lines, at
  the gate's ``need`` (``per_board x quantity``, raised to the catalog minimum)
  plus attrition (``--parts-attrition``, a percentage; 0 by default, so never
  more than needed unless the operator says so). A line the operator holds in
  their JLC inventory (``--inventory-covered``) is never bought, even when named.
* **Identity.** A parts purchase is keyed by :func:`purchase_key`, the sha256
  of the plan and of the lines bought. It is therefore idempotent for the same
  bundle/quantity and lines, and it neither blocks nor is blocked by the PCB
  checkout of the same plan. Its events carry ``kind: parts_cart``,
  ``for_plan_sha256`` and the ``parts`` bought, which :func:`covered_from_ledger`
  reads back so a later run can pass ``--inventory-covered``.
* **Never twice.** A line already recorded ``ordered`` for this plan is not
  added again (it is reported, with the ``--inventory-covered`` to pass), and
  an unresolved parts payment for this plan stops the leg until the operator
  has checked the account and cleared it by hand.
* **Cart steps.** Search, check the result names the exact part, set and read
  back the quantity, add to cart, open the cart and read its subtotal. Every
  selector is UNVERIFIED against the live site (#8629, #8478): while
  :data:`PARTS_SELECTORS_VERIFIED` is ``False`` the leg stops at each step and
  asks the operator to confirm the page before it acts.

Tests use synthetic pages only (``tests/test_jlc_parts_cart.py``); nothing in
the test suite can reach the site or spend money.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..export.submission_workflow import StockLine, StockReport
from . import jlc_payment as payment
from .jlc_ledger import PARTS_CART_KIND as KIND
from .jlc_ledger import (
    LedgerError,
    OrderLedger,
    PartsOrder,
    PlanStatus,
    describe_block,
    parts_history,
)
from .jlc_ledger import PartsHistory as PartsHistory
from .jlc_ledger import covered_from_ledger as covered_from_ledger
from .jlc_payment import CHECKOUT_SELECTORS, Approval, CheckoutAbort, CheckoutPage, Money

PARTS_CART_VERSION = "jlc-parts-cart-1"
#: The ledger ``kind`` of every event this leg writes.

#: Flip to True only after an attended run has confirmed every selector, path
#: and format below against the live site (and recorded fixtures, #8478).
PARTS_SELECTORS_VERIFIED = False

#: UNVERIFIED placeholders, in the style of ``jlc_site_driver.SELECTORS``. The
#: parts cart checks out through the same payment pages as the PCB cart, so the
#: payment selectors are the checkout leg's (``jlc_payment.CHECKOUT_SELECTORS``).
PARTS_SELECTORS: dict[str, str] = {
    "part_search": "input[data-kct=part-search]",
    "part_search_button": "[data-kct=part-search-button]",
    "part_result": "[data-kct=part-result]",
    "part_quantity": "input[data-kct=part-quantity]",
    "add_to_cart": "[data-kct=add-to-cart]",
    "view_cart": "[data-kct=parts-cart-button]",
    "cart_lines": "[data-kct=parts-cart-lines]",
    "cart_subtotal": "[data-kct=parts-subtotal]",
    **CHECKOUT_SELECTORS,
}

#: Paths the parts leg may be on (UNVERIFIED): the parts pages, the cart, and
#: ``/user-center/`` for the payment step, under the same ruling as the PCB leg.
PARTS_PATH_PREFIXES = ("/parts", "/cart", "/shoppingCart", "/user-center/")

#: Attrition is a whole percentage of the needed quantity, from none to doubling it.
MAX_ATTRITION_PCT = 100

_CATALOG = re.compile(r"^C\d+$")
_RESULT_CATALOG = re.compile(r"(?<![A-Z0-9])C[0-9]+(?![A-Z0-9])")
_CART_ROW = re.compile(r"(C[0-9]+)\s*[x×]\s*([1-9][0-9]*)", re.IGNORECASE | re.ASCII)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SUBJECT = "this plan's parts purchase"


class PartsPage(CheckoutPage, Protocol):
    """The parts search page also exposes the unique displayed quantity input."""

    def visible_input_value(self, selector: str) -> str: ...


@dataclass(frozen=True)
class PartLine:
    """One line to put in the Parts Cart: the stock gate's ``need`` plus attrition."""

    catalog_id: str
    need: int
    attrition: int
    stock: int | None
    status: str  # short | ok | unknown (a covered line is refused, never bought)

    @property
    def quantity(self) -> int:
        return self.need + self.attrition

    def as_dict(self) -> dict[str, Any]:
        return {
            "catalog_id": self.catalog_id,
            "need": self.need,
            "attrition": self.attrition,
            "quantity": self.quantity,
            "stock": self.stock,
            "status": self.status,
        }

    def ledger_dict(self) -> dict[str, Any]:
        return {"catalog_id": self.catalog_id, "quantity": self.quantity}


@dataclass(frozen=True)
class Purchase:
    """A parts purchase prepared against the ledger: what is left to buy, and its key."""

    plan_sha256: str
    lines: tuple[PartLine, ...]
    notes: tuple[str, ...]
    #: the ledger identity of this purchase; empty when nothing is left to buy
    key: str

    @property
    def nothing_to_buy(self) -> bool:
        return not self.lines


@dataclass
class PartsResult:
    state: str  # nothing-to-buy | rehearsed | ordered
    purchase_sha256: str
    plan_sha256: str
    approved_total: str
    order_id: str = ""
    charged_total: str = ""
    payment_method: str = "saved"
    parts: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "parts_cart_version": PARTS_CART_VERSION,
            "selectors_verified": PARTS_SELECTORS_VERIFIED,
            "state": self.state,
            "purchase_sha256": self.purchase_sha256,
            "plan_sha256": self.plan_sha256,
            "approved_total": self.approved_total,
            "order_id": self.order_id,
            "charged_total": self.charged_total,
            "payment_method": self.payment_method,
            "parts": list(self.parts),
            "steps": list(self.steps),
        }


# --- input: which lines, at what quantity ------------------------------------


def parse_catalog_ids(text: str | None) -> tuple[str, ...]:
    """``"c123, C456"`` -> ``("C123", "C456")``. Anything that is not an LCSC part number is refused."""
    ids: list[str] = []
    for raw in (text or "").split(","):
        code = raw.strip().upper()
        if not code:
            continue
        if not _CATALOG.fullmatch(code):
            raise CheckoutAbort("parts-list", f"{code!r} is not an LCSC part number (C123)")
        if code not in ids:
            ids.append(code)
    return tuple(ids)


def buy_quantity(need: int, attrition_pct: int) -> tuple[int, int]:
    """``(attrition, quantity)``: ``need`` raised by ``attrition_pct`` percent, rounded up."""
    extra = (need * attrition_pct + 99) // 100
    return extra, need + extra


def _check_attrition(attrition_pct: Any) -> None:
    if (
        isinstance(attrition_pct, bool)
        or not isinstance(attrition_pct, int)
        or not 0 <= attrition_pct <= MAX_ATTRITION_PCT
    ):
        raise CheckoutAbort(
            "attrition",
            f"attrition must be a whole percentage from 0 to {MAX_ATTRITION_PCT}, "
            f"not {attrition_pct!r}",
        )


def lines_to_buy(
    report: StockReport,
    *,
    explicit: Sequence[str] = (),
    attrition_pct: int = 0,
) -> tuple[PartLine, ...]:
    """The lines to put in the Parts Cart, from the stock gate's report.

    Without ``explicit``: every ``short`` line (a line whose stock is unknown is
    not a reason to buy). With it: the named lines, which must be BOM lines of
    this plan (their quantity comes from the plan, never from a guess) and must
    not be covered by the operator's own inventory. Each line is bought at the
    gate's ``need`` plus attrition.
    """
    _check_attrition(attrition_pct)
    if explicit:
        by_id = {line.catalog_id: line for line in report.lines}
        chosen: list[StockLine] = []
        for raw in explicit:
            code = (raw or "").strip().upper()
            line = by_id.get(code)
            if line is None:
                raise CheckoutAbort(
                    "parts-list",
                    f"{code} is not a BOM line of this plan, so its quantity is unknown; "
                    "refusing to guess",
                )
            if line.status == "covered":
                raise CheckoutAbort(
                    "parts-list", f"{code} is in --inventory-covered and is never bought"
                )
            chosen.append(line)
    else:
        chosen = [line for line in report.lines if line.status == "short"]
    return tuple(
        PartLine(
            line.catalog_id,
            line.need,
            buy_quantity(line.need, attrition_pct)[0],
            line.stock,
            line.status,
        )
        for line in chosen
    )


def result_names_part(code: str, shown: str) -> bool:
    """Whether the requested catalog ID is the only one in the displayed result."""
    return set(_RESULT_CATALOG.findall(shown.upper())) == {code.upper()}


# --- identity and history ----------------------------------------------------


def purchase_key(plan_sha256: str, lines: Sequence[PartLine]) -> str:
    """The ledger identity of this purchase: the plan, and exactly the lines bought."""
    document = json.dumps(
        {
            "plan_sha256": plan_sha256,
            "parts": sorted([line.catalog_id, line.quantity] for line in lines),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def describe(status: PlanStatus, ledger: OrderLedger, key: str = "") -> str:
    """The shared block text for this leg, naming the purchase key inside the
    clear instruction (an abort reason is capped at 400 characters, so a key
    appended after the ledger path would be cut off)."""
    text = describe_block(status, ledger, subject=_SUBJECT, key=key)
    if status.state == "ordered":
        return f"{text} Pass --inventory-covered for the parts it bought."
    return text


def prepare_purchase(lines: Sequence[PartLine], ledger: OrderLedger, plan_sha256: str) -> Purchase:
    """Settle what is left to buy: lines already ordered for this plan are left out,
    and an unresolved parts payment for this plan stops everything."""
    if not _SHA256.fullmatch(plan_sha256):
        raise CheckoutAbort("plan", "plan_sha256 must be a sha256 hex digest")
    try:
        history = parts_history(ledger, plan_sha256)
    except LedgerError as exc:
        raise CheckoutAbort("ledger", str(exc)) from None
    if history.unresolved_key:
        raise CheckoutAbort(
            "ledger",
            describe(
                PlanStatus("unresolved", time=history.unresolved), ledger, history.unresolved_key
            ),
        )
    keep: list[PartLine] = []
    notes: list[str] = []
    for line in lines:
        order = history.ordered.get(line.catalog_id)
        if order is None:
            keep.append(line)
        else:
            notes.append(_note(line, order))
    return Purchase(
        plan_sha256,
        tuple(keep),
        tuple(notes),
        purchase_key(plan_sha256, keep) if keep else "",
    )


def _note(line: PartLine, order: PartsOrder) -> str:
    return (
        f"{line.catalog_id}: already ordered for this plan (order {order.order_id}, charged "
        f"{order.charged_total}, {order.time}); not buying it again. "
        f"Pass --inventory-covered {line.catalog_id}"
    )


# --- the leg -----------------------------------------------------------------


def _add_part(run: payment.StepRun, page: PartsPage, line: PartLine) -> None:
    """Search, check the exact part, set and read back the quantity, add to cart."""
    code, quantity = line.catalog_id, str(line.quantity)

    def search() -> dict[str, Any]:
        page.fill(run.need("part_search"), code)
        page.click(run.need("part_search_button"))
        return {"catalog_id": code}

    run.confirm_unverified(f"search-{code}", "The JLC parts search box is shown.")
    run.step(f"search-{code}", search)

    part_step = f"part-{code}"
    quantity_step = f"quantity-{code}"
    add_step = f"add-{code}"

    def check_part(step: str) -> dict[str, Any]:
        shown = page.text(run.selectors["part_result"])
        if not result_names_part(code, shown):
            observed = shown.strip().upper()
            reason = f"the search result does not identify the requested part {code}"
            if re.fullmatch(r"C[0-9]{1,12}", observed):
                reason = f"the search result shows {observed}, expected {code}"
            raise CheckoutAbort(step, reason)
        return {"catalog_id": code}

    run.confirm_unverified(part_step, f"Part {code} is the result shown.")
    run.step(part_step, lambda: check_part(part_step))

    def check_quantity(step: str) -> dict[str, Any]:
        shown = page.visible_input_value(run.selectors["part_quantity"])
        if shown != quantity:
            reason = f"the quantity box does not show the requested quantity {quantity}"
            if re.fullmatch(r"[0-9]{1,6}", shown):
                reason = f"the quantity box shows {shown!r}, expected {quantity}"
            raise CheckoutAbort(step, reason)
        return {"quantity": line.quantity}

    def set_quantity() -> dict[str, Any]:
        page.fill(run.need("part_quantity"), quantity)
        return check_quantity(quantity_step)

    run.confirm_unverified(quantity_step, f"The quantity box for {code} is shown.")
    run.step(quantity_step, set_quantity)

    def add() -> dict[str, Any]:
        button = run.need("add_to_cart")
        # The result or input can change during confirmation and the pacing delay.
        check_part(add_step)
        check_quantity(add_step)
        page.click(button)
        return {}

    run.confirm_unverified(add_step, f"Add to cart adds {quantity} of {code} to the Parts Cart.")
    run.step(add_step, add)


def _verify_parts_rows(run: payment.StepRun, lines: Sequence[PartLine], step: str) -> None:
    """Compare every displayed LCSC code and quantity with this frozen purchase.

    The adapter returns one visible label per row. An unrecognised or ambiguous
    label must stop the purchase until the attended selector can be verified.
    """
    run.check_url(step)
    try:
        selector = run.need("cart_lines") if step == "parts-cart" else run.need("cart_items")
        shown = run.page.cart_text_rows(selector)
    except CheckoutAbort:
        raise
    except Exception:
        raise CheckoutAbort(step, "the parts and quantities could not be read") from None
    if len(shown) != len(lines):
        raise CheckoutAbort(step, f"the cart holds {len(shown)} line(s), expected {len(lines)}")
    actual = []
    for row in shown:
        match = _CART_ROW.fullmatch(row.strip())
        if match is None:
            raise CheckoutAbort(
                step, "a parts row does not identify exactly one LCSC code and quantity"
            )
        actual.append((match[1].upper(), match[2]))
    expected = [(line.catalog_id, str(line.quantity)) for line in lines]
    if sorted(actual) != sorted(expected):
        raise CheckoutAbort(step, "the cart's LCSC codes and quantities differ from this purchase")


def _read_cart(
    run: payment.StepRun,
    page: CheckoutPage,
    lines: Sequence[PartLine],
    say: Callable[[str], None],
) -> None:
    """Open the Parts Cart, check it holds exactly this purchase's lines, show the subtotal."""

    def open_cart() -> dict[str, Any]:
        page.click(run.need("view_cart"))
        return {}

    run.confirm_unverified(
        "view-cart", "The Parts Cart can be opened from this page (cart button)."
    )
    run.step("view-cart", open_cart)

    def read_cart() -> dict[str, Any]:
        _verify_parts_rows(run, lines, "parts-cart")
        return {"lines": len(lines), "subtotal": str(run.read_total("cart_subtotal"))}

    run.confirm_unverified(
        "parts-cart", "The Parts Cart lists exactly the parts and quantities above."
    )
    detail = run.step("parts-cart", read_cart)
    say(f"Parts Cart subtotal: {detail['subtotal']}")


def _approve_prompt(quoted: Money) -> str:
    return (
        f"To approve paying {quoted} for the parts in this cart, type that exact total "
        "(currency and amount); anything else stops.\n"
        f"{payment.JLC_TERMS}\n"
        "Approval: "
    )


def run_parts_purchase(
    page: PartsPage,
    *,
    lines: Sequence[PartLine],
    plan_sha256: str,
    approval: Approval,
    ledger: OrderLedger,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    shots_dir: Path,
    pay: bool = False,
    card_file: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> PartsResult:
    """Put ``lines`` in the JLC Parts Cart, then run the shared checkout core on it.

    ``state`` is ``"nothing-to-buy"`` when every line is already ordered for
    this plan (nothing was asked and the page was not touched), ``"rehearsed"``
    when the run stopped before the pay button, or ``"ordered"``. Raises
    :class:`~.jlc_payment.CheckoutAbort` for any stop before the pay click and
    :class:`~.jlc_payment.PaymentUnconfirmed` for a click without a recognised
    confirmation.
    """
    payment.require_attended_checkout()  # always; there is no parameter to skip it
    purchase = prepare_purchase(lines, ledger, plan_sha256)
    for note in purchase.notes:
        say(note)
    if purchase.nothing_to_buy:
        return PartsResult("nothing-to-buy", "", plan_sha256, "")
    key = purchase.key

    def explained(status: PlanStatus, lg: OrderLedger) -> str:
        return describe(status, lg, key)

    payment.check_not_ordered(ledger, key, explained)
    say("Parts purchase for this plan (JLC Parts Cart; attended, exact total approved):")
    for line in purchase.lines:
        stock = "unknown" if line.stock is None else line.stock
        say(
            f"  {line.catalog_id}: need {line.need} + attrition {line.attrition} = "
            f"buy {line.quantity}  (stock {stock}, {line.status})"
        )
    start = ask(
        "Attended parts purchase for this plan. Type 'parts' to start (anything else stops): "
    )
    if start.strip() != "parts":
        raise CheckoutAbort("start", "the operator did not start the parts purchase")

    run = payment.StepRun(
        page,
        Path(shots_dir),
        ask,
        say,
        sleep,
        selectors=PARTS_SELECTORS,
        prefixes=PARTS_PATH_PREFIXES,
        verified=lambda: PARTS_SELECTORS_VERIFIED,
    )
    for line in purchase.lines:
        _add_part(run, page, line)
    _read_cart(run, page, purchase.lines, say)

    def verify_current_coverage() -> None:
        # A concurrent purchase may have bought part of this cart under a different key.
        current = prepare_purchase(purchase.lines, ledger, plan_sha256)
        if current.notes:
            raise CheckoutAbort("ledger", f"Coverage changed after checkout. {current.notes[0]}")

    approved, order_id, charged, method = payment.pay_for_cart(
        run,
        page,
        ledger=ledger,
        key=key,
        approval=approval,
        ask=ask,
        say=say,
        pay=pay,
        card_file=card_file,
        expected_cart_lines=len(purchase.lines),
        verify_checkout=lambda: _verify_parts_rows(run, purchase.lines, "cart-lines"),
        verify_ledger=verify_current_coverage,
        kind=KIND,
        version=PARTS_CART_VERSION,
        open_expectation="The saved Parts Cart is shown with a checkout button.",
        lines_expectation="Checkout lists only the parts and quantities above.",
        approve_prompt=_approve_prompt,
        describe=explained,
        fields={
            "parts": [line.ledger_dict() for line in purchase.lines],
            "for_plan_sha256": plan_sha256,
        },
    )
    return PartsResult(
        "ordered" if order_id else "rehearsed",
        key,
        plan_sha256,
        str(approved),
        order_id,
        charged,
        method,
        [line.as_dict() for line in purchase.lines],
        run.steps,
    )
