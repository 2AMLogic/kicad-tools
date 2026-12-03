"""``kct submit-jlcpcb``: agent-prepared JLCPCB PCBA submission (issues #8465, #8466).

Composes the existing submission plan / stock / upload / review pieces via
:mod:`kicad_tools.export.submission_workflow`. By default it never places an
order. The opt-in ``--checkout`` leg (issue #8935, attended only) continues from
the saved cart to a payment whose exact total the operator approves; see
:mod:`kicad_tools.manufacturers.jlc_payment`. ``--buy-parts`` applies that same
leg to the JLC Parts Cart (issue #9093): the stock gate's short lines are bought
under the same opt-ins and attended check, by :mod:`kicad_tools.manufacturers.jlc_parts_cart`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ..export.submission_plan import SubmissionError
from ..export.submission_workflow import (
    WorkflowError,
    format_stock_failures,
    run_submission,
)
from .format_options import add_format_flag

if TYPE_CHECKING:
    from ..export.factory_selection import ExpectedPart, SelectionMapping
    from ..export.submission_workflow import WorkflowResult
    from ..manufacturers.jlc_ledger import OrderLedger
    from ..manufacturers.jlc_pcb_cart import PcbCartBinding
    from ..manufacturers.jlc_supplement import SupplementLine


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("bundle", help="Tapeout bundle directory (contains manifest.json)")
    parser.add_argument("--board", required=True, help="Board .kicad_pcb the bundle was cut from")
    parser.add_argument(
        "--schematic",
        required=True,
        help=(
            "Source .kicad_sch recorded in the signed readiness receipt for a declared project, "
            "or under the board directory for a board-local project"
        ),
    )
    parser.add_argument("--quantity", type=int, default=1, help="Boards to order (default: 1)")
    parser.add_argument("--output", "-o", required=True, help="New directory for plan and review")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preflight, prepare/verify, stock gate and review page only; no upload",
    )
    parser.add_argument(
        "--inventory-covered",
        metavar="C123,C456",
        default="",
        help="Catalog ids you explicitly hold in your JLC parts inventory (shown as covered)",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload the exact Gerber bytes via the API (needs JLC credentials and --reviewer)",
    )
    parser.add_argument("--reviewer", help="Your name; confirms the upload checklist")
    site = parser.add_argument_group(
        "website leg (attended only; stops at the saved cart, never orders)"
    )
    site.add_argument(
        "--website",
        action="store_true",
        help="Drive your own signed-in Chrome (CDP) to a saved cart; needs a TTY and the fields below",
    )
    site.add_argument(
        "--guided",
        action="store_true",
        help="Print the manual website checklist instead (fallback / kill switch)",
    )
    site.add_argument("--cdp-port", type=int, default=9222, help="Chrome debugging port")
    site.add_argument(
        "--lock-dir",
        help="Directory for the one-driver-per-browser lock (default: ~/.kct/locks)",
    )
    site.add_argument("--thickness-mm", help="Board thickness, e.g. 1.6 (never guessed)")
    site.add_argument("--outer-copper-oz", help="Outer copper weight, e.g. 1")
    site.add_argument("--inner-copper-oz", help="Inner copper weight (4+ layer boards)")
    site.add_argument("--has-tht", action="store_true", help="BOM has THT lines (Standard PCBA)")
    site.add_argument(
        "--match-mapping",
        help=(
            "JSON column mapping for JLC's part-matching CSV. Download the CSV manually "
            "and enter its path when prompted."
        ),
    )
    pay = parser.add_argument_group(
        "checkout leg (opt-in, attended only, off by default; issue #8935)",
        "Continues --website from the saved cart to JLC's payment step. Needs an "
        "approval naming the exact total. Without --pay it is a rehearsal that stops "
        "before the pay button (run that first).",
    )
    pay.add_argument(
        "--checkout",
        action="store_true",
        help="Continue from the saved cart to the payment step (needs --website and an approval)",
    )
    pay.add_argument(
        "--supplement-line",
        metavar="PREORDER/LINE",
        help="Use the existing pre-order line open in your browser. Without an approval, report its quote only.",
    )
    approval = pay.add_mutually_exclusive_group()
    approval.add_argument(
        "--auto",
        action="store_true",
        help="Show the final total and ask you to type it back to approve it",
    )
    approval.add_argument(
        "--approve-total",
        metavar="'USD 123.45'",
        help="Approve exactly this total (currency code and amount); any other total stops",
    )
    pay.add_argument(
        "--pay",
        action="store_true",
        help="Press the pay button once after the approval matches (default: stop before it)",
    )
    pay.add_argument(
        "--card-file",
        metavar="PATH",
        help="Mode-600 card file outside every git repository (default: the saved site method)",
    )
    pay.add_argument(
        "--clear-unconfirmed-payment",
        metavar="PLAN_OR_PAYMENT_KEY",
        help="Record that you checked your account and an unconfirmed attempt was NOT charged",
    )
    pay.add_argument(
        "--buy-parts",
        action="store_true",
        help=(
            "Buy the stock gate's short lines in a separate attended Parts Cart checkout "
            "(needs --checkout, a signed fab review, and --match-mapping for any new purchase)"
        ),
    )
    pay.add_argument(
        "--buy-parts-list",
        metavar="C123,C456",
        default="",
        help="Buy exactly these catalog ids (BOM lines of this plan) instead of every short line",
    )
    pay.add_argument(
        "--parts-attrition",
        type=int,
        default=0,
        metavar="PCT",
        help=(
            "Extra parts per line, as a percentage of the needed quantity rounded up "
            "(0 to 100, default: 0)"
        ),
    )
    add_format_flag(parser)


@contextmanager
def _attached_browser(args: argparse.Namespace):
    """The operator's own signed-in Chrome over CDP, under the one-driver-per-browser lock."""
    from ..manufacturers import jlc_site_driver as drv

    drv.require_attended()
    lock_dir = Path(args.lock_dir) if args.lock_dir else None
    with drv.browser_lock(args.cdp_port, lock_dir=lock_dir):
        page, close = drv.connect_attended_page(args.cdp_port)
        try:
            yield page
        finally:
            close()


def _read_factory_csv() -> bytes:
    path = input("Download JLC's part-matching export, then enter its path: ").strip()
    return Path(path).read_bytes()


def _factory_match_inputs(
    result: WorkflowResult, mapping_path: str | None, *, review_for: str | None = None
) -> tuple[list[ExpectedPart], SelectionMapping]:
    """Load the frozen expectations. An existing quote or a parts purchase must match before attach."""
    from ..export.factory_selection import ExpectedPart, SelectionMapping, compare_factory_selection

    if review_for and result.fab_review_signoff is None:
        raise WorkflowError(f"the {review_for} needs the signed fab review for this bundle")
    if not mapping_path:
        raise WorkflowError("--website needs --match-mapping")
    try:
        mapping = SelectionMapping(**json.loads(Path(mapping_path).read_text()))
    except (OSError, ValueError, TypeError):
        raise WorkflowError("cannot read the factory part-matching column mapping") from None

    plan = result.plan
    name = "expected-matches.json"
    try:
        data = (plan.directory / name).read_bytes()
    except OSError:
        raise WorkflowError("cannot read the frozen expected factory matches") from None
    if hashlib.sha256(data).hexdigest() != json.loads(plan.plan_bytes)["outputs"][name]["sha256"]:
        raise WorkflowError("the expected factory matches differ from the frozen plan")
    expected = [
        ExpectedPart(reference=m["reference"], catalog_id=m["catalog_id"]) for m in json.loads(data)
    ]
    if review_for:
        try:
            matches = compare_factory_selection(
                expected, _read_factory_csv(), mapping, source_kind="factory_selected_csv"
            )
        except (EOFError, OSError, TypeError, ValueError):
            raise WorkflowError(
                "the factory part-matching export or its column mapping could not be read"
            ) from None
        if not matches["comparison_matches"]:
            raise WorkflowError("the factory part selection differs from the signed plan")
    return expected, mapping


def _website_leg(args: argparse.Namespace, result, out: Path) -> int:
    from ..export.submission_review import render_review_page
    from ..manufacturers import jlc_site_driver as drv
    from ..manufacturers.jlc_pcb_cart import PcbCartBinding, pcb_gerber_upload

    plan = result.plan
    core = json.loads(plan.plan_bytes)
    sides = core["settings"]["assembly_sides"]
    side = "both" if len(sides) > 1 else sides[0]
    spec = drv.SiteOrderSpec(
        layers=core["settings"]["board_layers"],
        quantity=core["board_quantity"],
        thickness_mm=args.thickness_mm or "",
        outer_copper_oz=args.outer_copper_oz or "",
        inner_copper_oz=args.inner_copper_oz,
        assembly_side=side,
        has_tht=bool(args.has_tht),
    )
    names = {"gerber": "gerbers.zip", "bom": "bom.csv", "cpl": "cpl.csv"}
    inputs = drv.SiteInputs(
        gerber=plan.directory / names["gerber"],
        bom=plan.directory / names["bom"],
        cpl=plan.directory / names["cpl"],
        sha256={r: core["outputs"][n]["sha256"] for r, n in names.items()},
    )
    if args.guided:
        print("Guided checklist (do these yourself; stop at the saved cart):")
        for line in drv.guided_checklist(spec, inputs):
            print(f"  {line}")
        from ..parts.jlc_env import JLCContact

        for line in JLCContact.from_env().guided_lines(show_values=sys.stdout.isatty()):
            print(f"  {line}")
        return 0
    supplement_line = getattr(args, "supplement_line", None)
    try:
        expected, mapping = _factory_match_inputs(
            result, args.match_mapping, review_for="supplement" if supplement_line else None
        )
    except WorkflowError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    supplement = None
    if supplement_line:
        from ..manufacturers.jlc_supplement import SupplementLine

        supplement = SupplementLine(
            supplement_line, frozenset(part.catalog_id for part in expected)
        )

    checkout_rc: int | None = None
    pcb_cart = (
        PcbCartBinding(plan.sha256, spec.quantity)
        if getattr(args, "checkout", False) and supplement is None
        else None
    )
    try:
        with _attached_browser(args) as page:
            if supplement:
                # This obligation already exists. The buyer has opened its quote
                # in the attached tab; no PCB order is uploaded or added to the cart.
                return _report_checkout(
                    _checkout_leg(args, plan, page, out, supplement=supplement),
                    existing_preorder=True,
                )
            with pcb_gerber_upload(inputs.gerber, pcb_cart) as gerber:
                site = drv.run_driver(
                    page,
                    spec,
                    replace(inputs, gerber=gerber),
                    expected,
                    mapping,
                    _read_factory_csv,
                    out / "site-screenshots",
                    fab_review_signed=result.fab_review_signoff is not None,
                )
            if pcb_cart is not None:
                uploaded = site.uploaded_hashes.get(pcb_cart.upload_name)
                verified_cart = pcb_cart if uploaded == inputs.sha256["gerber"] else None
                # Issue #9151: report the outcome before close() and
                # render_review_page can fail -- after a payment the
                # ORDERED line (or the unconfirmed instruction) must not
                # be hidden by a teardown error.
                checkout_rc = _report_checkout(
                    _checkout_leg(args, plan, page, out, pcb_cart=verified_cart)
                )
    except drv.DriverAbort as exc:
        print(f"ABORTED at {exc.step}: {exc.reason}", file=sys.stderr)  # sanitised by DriverAbort
        if exc.screenshot:
            print(f"screenshot: {out / 'site-screenshots' / exc.screenshot}", file=sys.stderr)
        if supplement:
            return 2
        print("Nothing was submitted. Continue by hand (--guided):", file=sys.stderr)
        for line in drv.guided_checklist(spec, inputs):
            print(f"  {line}", file=sys.stderr)
        return 2
    page_out = render_review_page(
        plan,
        destination=out / "review-page-cart",
        stock=result.stock.as_dict(),
        site=site.as_dict(),
        fab_review_signoff=result.fab_review_signoff,
        fab_dfm=result.fab_dfm,
    )
    print(f"cart: {drv.printable(site.cart_url)}  (state: {site.state})")
    print(f"review page: {page_out.directory}")
    return 0 if checkout_rc is None else checkout_rc


def _checkout_run_dir(plan_sha256: str, leg: str = "checkout", *, unique: bool = False) -> Path:
    """Private per-run directory beside the ledger (under $HOME, never inside ``-o``).

    The checkout screenshots and receipt can show the order number, the charged
    total, your address and a masked card, and ``-o`` may be inside a git
    repository, so none of it is written there.
    """
    import time as _time

    from ..manufacturers import jlc_ledger

    stamp = _time.strftime("%Y%m%dT%H%M%SZ", _time.gmtime())
    ledger_dir = jlc_ledger.default_ledger_dir()
    parent = ledger_dir / leg
    name = f"{plan_sha256[:16]}-{stamp}"
    run_dir = parent / name
    # Create each parent privately even when the process has a permissive umask.
    try:
        for directory in (ledger_dir, parent):
            directory.mkdir(mode=0o700, exist_ok=True)
        if unique:
            import tempfile

            return Path(tempfile.mkdtemp(prefix=name + "-", dir=parent))
        run_dir.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise OSError(exc.errno, f"cannot create {run_dir}: {exc.strerror}") from None
    os.chmod(run_dir, 0o700)
    return run_dir


def _write_private(path: Path, payload: dict) -> None:
    from ..export._fsutil import open_nofollow

    fd = open_nofollow(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _checkout_leg(
    args: argparse.Namespace,
    plan,
    page,
    out: Path,
    *,
    pcb_cart: PcbCartBinding | None = None,
    supplement: SupplementLine | None = None,
) -> tuple[str, object, Path | None]:
    """Use the saved PCB cart or the factory pre-order the buyer has already opened."""
    from ..manufacturers import jlc_payment as pay
    from ..manufacturers.jlc_ledger import OrderLedger

    approval = None
    if args.approve_total or args.auto:
        approval = pay.Approval(
            pay.parse_approval(args.approve_total) if args.approve_total else None
        )
    ledger = OrderLedger()  # always the default ledger under $HOME; no flag moves it
    try:
        run_dir = (
            _checkout_run_dir(supplement.payment_key, unique=True)
            if supplement
            else _checkout_run_dir(plan.sha256)
        )
    except OSError as exc:
        reason = f"cannot create the checkout run directory ({exc.strerror})"
        return ("aborted", pay.CheckoutAbort("run-dir", reason), None)
    try:
        if supplement is None and pcb_cart is None:
            raise pay.CheckoutAbort(
                "saved-cart-binding",
                "the saved-cart receipt does not identify the frozen Gerber upload",
            )
        done = pay.run_checkout(
            page,
            plan_sha256=plan.sha256,
            pcb_cart=pcb_cart,
            approval=approval,
            ledger=ledger,
            ask=input,
            say=print,
            shots_dir=run_dir,
            pay=bool(args.pay),
            card_file=Path(args.card_file).expanduser() if args.card_file else None,
            supplement=supplement,
        )
    except pay.PaymentUnconfirmed as exc:
        return ("unconfirmed", exc, run_dir)
    except pay.CheckoutAbort as exc:
        return ("aborted", exc, run_dir)
    return ("done", done, run_dir)


#: What each leg that pays is called in the operator's output and on disk:
#: ``(name, ORDERED line, STOPPED line, what is saved, receipt file, version field)``.
_LEGS = {
    "checkout": (
        "checkout",
        "ORDERED",
        "CHECKOUT STOPPED",
        "The cart is saved; you can pay it yourself.",
        "checkout-receipt.json",
        "checkout_version",
    ),
    "parts-cart": (
        "parts purchase",
        "PARTS ORDERED",
        "PARTS PURCHASE STOPPED",
        "The Parts Cart is saved; you can pay it yourself.",
        "parts-cart-receipt.json",
        "parts_cart_version",
    ),
}


def _report_checkout(
    outcome: tuple[str, object, Path | None],
    leg: str = "checkout",
    *,
    existing_preorder: bool = False,
) -> int:
    """Print the outcome FIRST (order number, or what to check), then write the receipt.

    A receipt-write failure after a real payment must never hide the outcome.
    """
    from ..manufacturers import jlc_parts_cart as cart
    from ..manufacturers import jlc_payment as pay

    name, ordered, stopped, saved, receipt_name, version_key = _LEGS[leg]
    version = cart.PARTS_CART_VERSION if leg == "parts-cart" else pay.CHECKOUT_VERSION
    kind, value, run_dir = outcome
    if kind == "done":
        assert isinstance(value, pay.CheckoutResult | cart.PartsResult)
        if value.state == "ordered":
            print(f"{ordered}: order {value.order_id}, charged {value.charged_total}")
        elif value.state == "rehearsed":
            print(f"{name} rehearsed to the pay button; approved {value.approved_total}")
        elif (
            isinstance(value, pay.CheckoutResult)
            and value.state == "reported"
            and value.supplement_quote
        ):
            print(
                f"Quote reported for {value.supplement_quote.line.reference}. No payment attempted."
            )
        else:
            print("nothing to buy: every line is already ordered for this plan")
        payload: dict = value.as_dict()
        rc = 0
    else:
        assert isinstance(value, pay.CheckoutAbort | pay.PaymentUnconfirmed)
        if kind == "unconfirmed":
            print(f"PAYMENT UNCONFIRMED at {value.step}: {value.reason}", file=sys.stderr)
            rc = 3
        else:
            print(f"{stopped} at {value.step}: {value.reason}", file=sys.stderr)
            if existing_preorder:
                print("This run did not attempt a new payment.", file=sys.stderr)
            else:
                print(f"Nothing was paid. {saved}", file=sys.stderr)
            rc = 2
        payload = {
            version_key: version,
            "state": "payment-unconfirmed" if kind == "unconfirmed" else "not-ordered",
            "step": value.step,
            "reason": value.reason,
        }
    if run_dir is None:
        return rc
    receipt = run_dir / receipt_name
    stream = sys.stdout if rc == 0 else sys.stderr
    try:
        _write_private(receipt, payload)
    except OSError as exc:
        print(
            f"warning: could not write the {name} receipt {receipt} ({exc.strerror}); "
            "the outcome above stands, so write it down",
            file=sys.stderr,
        )
        return rc
    print(f"{name} receipt: {receipt}", file=stream)
    return rc


def _parts_preflight(args: argparse.Namespace) -> str | None:
    """Refusal text for an inconsistent parts-purchase request, else None.

    The parts purchase is reached only through the checkout leg's own opt-ins
    (``--website --checkout`` and an approval), so this adds no mode of its own.
    """
    from ..manufacturers import jlc_parts_cart as cart

    try:
        explicit = cart.parse_catalog_ids(getattr(args, "buy_parts_list", "") or "")
    except cart.CheckoutAbort as exc:
        return f"--buy-parts-list: {exc.reason}"
    attrition = getattr(args, "parts_attrition", 0)
    if not 0 <= attrition <= cart.MAX_ATTRITION_PCT:
        return f"--parts-attrition must be from 0 to {cart.MAX_ATTRITION_PCT}, not {attrition}"
    covered = {c.strip().upper() for c in args.inventory_covered.split(",") if c.strip()}
    both = sorted(set(explicit) & covered)
    if both:
        return f"--buy-parts-list: {', '.join(both)} is in --inventory-covered and is never bought"
    return None


def _checkout_preflight(args: argparse.Namespace) -> str | None:
    """Refusal text for an inconsistent or unattended checkout request, else None."""
    supplement = getattr(args, "supplement_line", None)
    wants = args.auto or args.approve_total or args.pay or args.card_file or supplement is not None
    if not args.checkout:
        if wants:
            return "--auto, --approve-total, --pay, --card-file and --supplement-line only apply with --checkout"
        if getattr(args, "buy_parts", False):
            return "--buy-parts only applies with --checkout: it is that leg, applied to the Parts Cart"
        if getattr(args, "buy_parts_list", "") or getattr(args, "parts_attrition", 0):
            return "--buy-parts-list and --parts-attrition only apply with --buy-parts"
        return None
    if not args.website or args.guided or args.dry_run:
        return "--checkout continues the --website leg; use it with --website only"
    buy_parts = bool(getattr(args, "buy_parts", False))
    if buy_parts and supplement is not None:
        return "--buy-parts and --supplement-line request separate purchases; choose one per run"
    if not buy_parts and (
        getattr(args, "buy_parts_list", None) or getattr(args, "parts_attrition", None)
    ):
        return "--buy-parts-list and --parts-attrition only apply with --buy-parts"
    if supplement is not None:
        from ..manufacturers.jlc_supplement import validate_reference

        try:
            validate_reference(supplement)
        except ValueError as exc:
            return str(exc)
        if args.upload:
            return "--supplement-line applies to an existing pre-order and cannot be combined with --upload"
    if not (args.auto or args.approve_total) and (not supplement or args.pay or args.card_file):
        return "--checkout needs an approval: --auto (type the total) or --approve-total"
    from ..manufacturers import jlc_payment as pay

    if args.approve_total:
        try:
            pay.parse_approval(args.approve_total)
        except pay.MoneyError as exc:
            return f"--approve-total: {exc}"
    if getattr(args, "buy_parts", False):
        parts = _parts_preflight(args)
        if parts:
            return parts
    try:
        pay.require_attended_checkout()
        if args.card_file:
            pay.check_card_file(Path(args.card_file).expanduser())
    except pay.CheckoutAbort as exc:
        return exc.reason
    return None


def _clear_unconfirmed(args: argparse.Namespace) -> int:
    from ..manufacturers import jlc_payment as pay
    from ..manufacturers.jlc_ledger import OrderLedger, clear_unconfirmed

    try:
        pay.require_attended_checkout()
    except pay.CheckoutAbort as exc:
        print(f"REFUSED: {exc.reason}", file=sys.stderr)
        return 2
    from ..manufacturers.jlc_ledger import LedgerError

    ledger = OrderLedger()
    try:
        with ledger.locked():
            cleared = clear_unconfirmed(ledger, args.clear_unconfirmed_payment, input)
    except LedgerError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    if cleared:
        print("Recorded: the unconfirmed attempt was not charged. A new checkout may run.")
        return 0
    print("Nothing recorded (no unresolved attempt for that plan, or not confirmed).")
    return 2


def _ordered_parts(result: WorkflowResult, ledger: OrderLedger | None = None) -> list[str]:
    """Only short or unknown lines with a confirmed order can be suggested as covered."""
    blocked = {
        line.catalog_id for line in result.stock.lines if line.status in ("short", "unknown")
    }
    if not blocked:
        return []
    from ..manufacturers.jlc_ledger import LedgerError, OrderLedger, covered_from_ledger

    try:
        ordered = covered_from_ledger(ledger or OrderLedger(), result.plan.sha256)
    except LedgerError:
        return []
    return sorted(blocked.intersection(ordered))


def _print_stock_state(result, ordered: list[str]) -> None:
    """The stock gate as this run leaves it, and what a later run should pass."""
    for failure in format_stock_failures(result.stock):
        print(f"  STOCK: {failure}")
    if ordered:
        ids = ",".join(ordered)
        print(f"  ledger: {ids} already ordered for this plan; pass --inventory-covered {ids}")


def _run_parts(
    args: argparse.Namespace, page, purchase, ledger, run_dir: Path
) -> tuple[str, object, Path]:
    """Run the parts leg on the attached page; turn its stops into an outcome tuple."""
    from ..manufacturers import jlc_parts_cart as cart
    from ..manufacturers import jlc_payment as pay

    approval = pay.Approval(pay.parse_approval(args.approve_total) if args.approve_total else None)
    try:
        done = cart.run_parts_purchase(
            page,
            lines=purchase.lines,
            plan_sha256=purchase.plan_sha256,
            approval=approval,
            ledger=ledger,
            ask=input,
            say=print,
            shots_dir=run_dir,
            pay=bool(args.pay),
            card_file=Path(args.card_file).expanduser() if args.card_file else None,
        )
    except pay.PaymentUnconfirmed as exc:
        return ("unconfirmed", exc, run_dir)
    except pay.CheckoutAbort as exc:
        return ("aborted", exc, run_dir)
    return ("done", done, run_dir)


def _bought_ids(outcome: tuple[str, object, Path | None]) -> set[str]:
    """The catalog ids a completed parts purchase bought in this run."""
    from ..manufacturers import jlc_parts_cart as cart

    kind, value, _ = outcome
    if kind != "done" or not isinstance(value, cart.PartsResult) or value.state != "ordered":
        return set()
    return {str(part["catalog_id"]) for part in value.parts}


def _parts_leg(args: argparse.Namespace, result) -> int:
    """Run the opt-in parts purchase leg after the stock gate (issue #9093).

    A ``--buy-parts`` run is this one purchase and nothing else: the PCB/PCBA
    website leg does not run in it. Buying parts does not change the gate, so
    the run ends by naming the ``--inventory-covered`` the next run needs.
    """
    from ..manufacturers import jlc_parts_cart as cart
    from ..manufacturers.jlc_ledger import OrderLedger

    ledger = OrderLedger()  # always the default ledger under $HOME; no flag moves it
    try:
        lines = cart.lines_to_buy(
            result.stock,
            explicit=cart.parse_catalog_ids(args.buy_parts_list),
            attrition_pct=args.parts_attrition,
        )
        purchase = cart.prepare_purchase(lines, ledger, result.plan.sha256)
    except cart.CheckoutAbort as exc:
        print(f"PARTS PURCHASE STOPPED at {exc.step}: {exc.reason}", file=sys.stderr)
        _print_stock_state(result, _ordered_parts(result))
        return 2
    for note in purchase.notes:
        print(note)
    if purchase.nothing_to_buy:
        why = "every line is already ordered for this plan" if purchase.notes else "no short line"
        print(f"nothing to buy: {why}")
        rc = 1 if result.stock.blocked else 0
    else:
        rc = _parts_purchase(args, result, purchase, ledger)
    print(f"stock gate: {'BLOCKED' if result.stock.blocked else 'pass'}")
    _print_stock_state(result, _ordered_parts(result, ledger))
    return rc


def _parts_purchase(args: argparse.Namespace, result, purchase, ledger) -> int:
    """Authorize the new parts cart before opening it, then report its checkout outcome."""
    try:
        _factory_match_inputs(result, args.match_mapping, review_for="parts purchase")
    except WorkflowError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    from ..manufacturers import jlc_site_driver as drv

    try:
        run_dir = _checkout_run_dir(result.plan.sha256, leg="parts-cart")
    except OSError as exc:
        print(
            f"PARTS PURCHASE STOPPED at run-dir: cannot create the checkout run "
            f"directory ({exc.strerror})",
            file=sys.stderr,
        )
        return 2
    try:
        with _attached_browser(args) as page:
            outcome = _run_parts(args, page, purchase, ledger, run_dir)
            rc = _report_checkout(outcome, leg="parts-cart")
            bought = _bought_ids(outcome)
            if bought:
                ids = ",".join(sorted(bought | set(_ordered_parts(result, ledger))))
                print(f"next run: add --inventory-covered {ids}")
            return rc
    except drv.DriverAbort as exc:
        print(f"ABORTED at {exc.step}: {exc.reason}", file=sys.stderr)  # sanitised by DriverAbort
        if exc.screenshot:
            print(f"screenshot: {run_dir / exc.screenshot}", file=sys.stderr)
        print("Nothing was paid. Buy the parts by hand, or re-run once the browser is free.")
        return 2


def run(args: argparse.Namespace) -> int:
    from ..parts.jlc_env import load_jlc_env
    from ..parts.jlcpcb_api import JLCCredentials, JLCOpenAPIClient
    from ..parts.lcsc_inventory import LCSCInventorySource

    if args.dry_run and args.website:
        # Issue #8465: a dry run never touches the website. Refuse before the
        # preflight so nothing is written and nothing is contacted.
        print(
            "REFUSED: --dry-run never touches the website; drop --dry-run to run "
            "--website (without --upload nothing is sent to the API), or use --guided",
            file=sys.stderr,
        )
        return 2
    if getattr(args, "clear_unconfirmed_payment", None):
        return _clear_unconfirmed(args)
    refusal = _checkout_preflight(args)
    if refusal:
        # Before the preflight: nothing is written and nothing is contacted.
        print(f"REFUSED: {refusal}", file=sys.stderr)
        return 2
    load_jlc_env(Path(args.board))
    credentials = JLCCredentials.from_env()
    inventory_source: JLCOpenAPIClient | LCSCInventorySource | None = None
    if credentials:
        inventory_source = JLCOpenAPIClient(credentials)
    else:
        # Issue #8539: no OpenAPI keys -> anonymous LCSC reads unblock the
        # dry-run / website / guided legs. They never satisfy --upload, which
        # keeps requiring credentials (enforced by run_submission).
        inventory_source = LCSCInventorySource()
    upload = bool(args.upload)
    covered = [c for c in args.inventory_covered.split(",") if c.strip()]
    try:
        result = run_submission(
            bundle_root=Path(args.bundle),
            board=Path(args.board),
            schematic=Path(args.schematic),
            quantity=args.quantity,
            output_dir=Path(args.output),
            dry_run=bool(args.dry_run),
            inventory_source=inventory_source,
            inventory_covered=covered,
            upload=upload,
            reviewer=args.reviewer,
            credentials=credentials,
        )
    except (WorkflowError, SubmissionError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    failures = list(format_stock_failures(result.stock))
    if args.guided:
        # The manual checklist never touches the site, so a blocked stock gate
        # does not stop it; the stock state is printed beside it instead.
        state = "BLOCKED" if result.stock.blocked else "pass"
        print(f"stock gate: {state}")
        _print_stock_state(result, _ordered_parts(result))
        return _website_leg(args, result, Path(args.output))
    if getattr(args, "buy_parts", False):
        # Issue #9093: the opt-in parts purchase is this run's one purchase; the
        # PCB/PCBA website leg does not run in the same invocation.
        return _parts_leg(args, result)
    if args.website and (not result.stock.blocked or getattr(args, "supplement_line", None)):
        # A supplement settles an existing pre-order. Current stock controls
        # the creation of a new PCB cart, not the settlement of that obligation.
        return _website_leg(args, result, Path(args.output))
    if args.website:
        print("website leg skipped: the stock gate is blocked", file=sys.stderr)
    ordered = _ordered_parts(result)
    if getattr(args, "format", "text") == "json":
        print(
            json.dumps(
                {
                    "states": dict(result.states),
                    "stock_failures": failures,
                    "review_page": str(result.page.directory),
                    "stock_blocked": bool(result.stock.blocked),
                    **({"parts_ordered": ordered} if ordered else {}),
                },
                indent=2,
            )
        )
        return 1 if result.stock.blocked else 0
    for key, value in result.states.items():
        print(f"{key}: {value}")
    _print_stock_state(result, ordered)
    print(f"review page: {result.page.directory}")
    return 1 if result.stock.blocked else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kct submit-jlcpcb", description=__doc__)
    add_arguments(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
