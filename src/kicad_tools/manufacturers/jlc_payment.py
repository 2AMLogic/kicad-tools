"""Opt-in, attended, exact-total-approved JLCPCB checkout leg (issue #8935).

This is the ONLY module in kicad-tools that can press a pay button. It is
reached from the attended ``kct submit-jlcpcb --website --checkout`` command.
The PCB cart, the separate Parts Cart (:mod:`.jlc_parts_cart`) and an existing
pre-order supplement all use the same exact-total and confirmation checks.
The PCB cart is created only after its stock, sign-off and factory-match
gates. A supplement requires a signed bundle, a factory match and fab-review
sign-off before the buyer can inspect or settle the existing obligation.

Authorization (operator rulings on #8935, 2026-11-16 and 2026-11-17): kct may
request the fab's ``/user-center/`` and cart host **only inside an attended
session in which the operator approves the exact total for that order**. No
monthly budget, no unattended, scheduled, background or batch checkout, and
nothing that can pay without an approval naming that order's exact total.

Safety properties (each covered by a test in ``tests/test_jlc_payment.py``):

1. **Exact-total approval.** The approval is a :class:`Money` (ISO currency
   code + decimal amount). It is compared, to the cent and currency, with the
   total read from the payment step *after* the payment method is chosen (so
   shipping, tax, fees and coupons are in it), and again immediately before the
   pay click. Any mismatch raises :class:`CheckoutAbort` naming both numbers;
   nothing is clicked and nothing is recorded.
2. **Attended only (a heuristic, not a security boundary).**
   :func:`require_attended_checkout` refuses without an interactive foreground
   terminal on stdin/stdout/stderr, when any CI, scheduler, Loom, agent-harness
   or MCP marker is in the environment (see :data:`UNATTENDED_ENV_MARKERS`,
   :data:`UNATTENDED_ENV_PREFIXES`), and when Playwright debug logging would
   print typed values. The operator must also type ``checkout`` to start. This
   stops accidental and routine automated use; it does NOT stop a determined
   caller: a pty wrapper with a scrubbed environment passes the checks, and any
   Python code can replace :func:`require_attended_checkout` in this module.
   :func:`run_checkout` always calls it and takes no parameter to skip it.
3. **Card data.** Optional; the saved site payment method is the default. A
   card file must be a regular file (not a symlink) owned by the user, mode
   exactly 600, and outside every git repository (:func:`check_card_file`). It
   is read only at the fill step (:func:`load_card`) into a :class:`CardSecret`
   that redacts itself under ``str``/``repr``/``format`` and refuses
   pickling/JSON. After the fill the object drops its references
   (:meth:`CardSecret.wipe`); Python strings are immutable, so the values stay
   in process memory until garbage-collected, and they cross the CDP connection
   to Chrome. Values are typed only into the fab's own page, never into the
   environment, process arguments, logs, receipts, ledger, screenshots or
   exception messages (browser failures are reported without page text).
4. **``ordered`` only from a confirmation page.** After the single pay click,
   the order is recorded ``ordered`` only if the URL changed to a confirmation
   path, the page shows the confirmation marker, a well-formed order id and a
   charged total equal to the approval, and (while selectors are unverified)
   the operator confirms the page. Anything else records
   ``payment-unconfirmed``, prints a check-your-account instruction and is
   never retried.
5. **Idempotence.** :class:`.jlc_ledger.OrderLedger` (under ``$HOME``) is
   checked at the start and again, under an exclusive lock held across the
   check and the write, immediately before ``payment-attempted`` is fsynced
   and the pay button clicked. A plan already ``ordered`` (or with an
   unresolved attempt) stops before any click. The protection is only as good
   as the ledger file: deleting it or running with a different ``HOME``
   removes it.
6. **Request scope.** UI clicks only, one at a time, at human pace
   (:data:`HUMAN_PACE_S` between actions), no navigation, no HTTP client, no
   retries, no polling loops. URLs are checked after every step against the
   leg's path prefixes (:data:`CHECKOUT_PATH_PREFIXES` for this leg) on the
   allowed hosts; robots.txt-disallowed API and export paths still abort.

UNVERIFIED against the live site: every selector in :data:`CHECKOUT_SELECTORS`,
the checkout and confirmation paths, the order-id pattern and the money
formats. While :data:`CHECKOUT_SELECTORS_VERIFIED` is ``False`` the leg stops
at each step and asks the operator to confirm the page matches before it acts.
The documented first run is a rehearsal (``--checkout`` without ``--pay``),
which goes as far as the approved total and stops before the pay button.

Known limitations:

* **Time of check to time of use.** The total is re-read right before the
  click, but the click is not bound to the DOM state that was read (Playwright
  cannot read and click atomically). The window is the pay-button lookup, the
  URL check and the ledger fsync: milliseconds, not zero.
* **Rehearsal then pay.** The paying run drives the website leg again, which
  saves another cart line. If the checkout then lists two lines, the run stops
  at ``cart-lines`` and pays nothing; remove the rehearsal's line from the cart
  in the browser and run again.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import sys
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from .jlc_ledger import LedgerError, OrderLedger, PlanStatus, describe_block
from .jlc_pcb_cart import PcbCartBinding
from .jlc_site_driver import ALLOWED_HOSTS, DriverAbort, SitePage
from .jlc_supplement import SupplementLine

CHECKOUT_VERSION = "jlc-checkout-1"

#: Flip to True only after an attended run has confirmed every selector, path
#: and format below against the live site (and recorded fixtures, #8478).
CHECKOUT_SELECTORS_VERIFIED = False

#: UNVERIFIED placeholders, in the style of ``jlc_site_driver.SELECTORS``.
CHECKOUT_SELECTORS: dict[str, str] = {
    "checkout_button": "[data-kct=checkout]",
    "cart_items": "[data-kct=cart-items]",
    "saved_payment_method": "[data-kct=saved-payment-method]",
    "card_name": "input[data-kct=card-name]",
    "card_number": "input[data-kct=card-number]",
    "card_expiry": "input[data-kct=card-expiry]",
    "card_cvc": "input[data-kct=card-cvc]",
    "order_total": "[data-kct=order-total]",
    "currency": "[data-kct=currency]",
    "pay_button": "[data-kct=pay]",
    "order_confirmed": "[data-kct=order-confirmed]",
    "order_number": "[data-kct=order-number]",
    "charged_total": "[data-kct=charged-total]",
    "supplement_lines": "[data-kct=supplement-lines]",
    "supplement_catalog": "[data-kct=supplement-catalog-id]",
    "supplement_estimate": "[data-kct=supplement-original-quote]",
    "supplement_final": "[data-kct=supplement-final-quote]",
    "supplement_due": "[data-kct=supplement-amount-due]",
    "supplement_checkout": "[data-kct=supplement-checkout]",
    "confirmed_supplement": "[data-kct=confirmed-supplement-line]",
}

#: Paths the checkout leg may be on (UNVERIFIED). ``/user-center/`` is allowed
#: here and only here, under the 2026-11-17 ruling.
CHECKOUT_PATH_PREFIXES = ("/cart", "/shoppingCart", "/user-center/")
#: Paths a completed-payment confirmation page may be on (UNVERIFIED).
CONFIRMATION_PATH_PREFIXES = (
    "/user-center/order/success",
    "/user-center/pay-success",
    "/pay/success",
)
_HTTPS_AUTHORITIES = {authority for host in ALLOWED_HOSTS for authority in (host, f"{host}:443")}
#: robots.txt-disallowed prefixes that stay forbidden even during checkout.
STILL_DISALLOWED = (
    "/api",
    "/smtOrder/downloadNoMatchBomList",
    "/shoppingCart/smtGood/downloadNoMatchBomList",
)
#: A JLC order id as shown on the confirmation page (UNVERIFIED pattern).
ORDER_ID_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{5,39}$")

#: Seconds between actions: a person reads the page before clicking.
HUMAN_PACE_S = 1.5

JLC_TERMS = (
    "JLCPCB terms: an order is charged when you pay; in-stock and global-sourcing parts "
    "cannot be cancelled once paid, and pre-order parts cannot be cancelled once quoted."
)

#: Any of these in the environment means "not an attended operator terminal".
UNATTENDED_ENV_MARKERS = (
    "CI",
    "CONTINUOUS_INTEGRATION",
    "BUILD_ID",
    "BUILD_NUMBER",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "CIRCLECI",
    "TRAVIS",
    "JENKINS_URL",
    "TF_BUILD",
    "TEAMCITY_VERSION",
    "APPVEYOR",
    "DRONE",
    "CODEBUILD_BUILD_ID",
    "BITBUCKET_BUILD_NUMBER",
    # schedulers / service managers
    "INVOCATION_ID",
    "JOURNAL_STREAM",
    # agent harnesses and MCP servers
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "MCP_SERVER",
    "KCT_MCP",
    "PYTEST_CURRENT_TEST",
)
UNATTENDED_ENV_PREFIXES = ("LOOM_", "CODEX_", "OPENCODE", "SQUAD_", "MCP_", "KCT_MCP")


class CheckoutAbort(DriverAbort):
    """Stopped before the pay click; nothing was paid and nothing recorded.

    Like every :class:`DriverAbort`, the reason is passed through
    ``jlc_site_driver.printable``, so page text cannot put control characters
    on the operator's terminal.
    """


class PaymentUnconfirmed(DriverAbort):
    """The pay click happened (or may have) but no confirmation page was recognised."""


class CheckoutPage(SitePage, Protocol):
    def pcb_cart_rows(self, selector: str) -> Sequence[tuple[str, str]]: ...

    def cart_text_rows(self, selector: str) -> Sequence[str]: ...

    def fill(self, selector: str, value: str) -> None: ...


# --- attended --------------------------------------------------------------


def unattended_reasons(
    env: Mapping[str, str] | None = None,
    *,
    streams: Sequence[Any] | None = None,
    foreground: Callable[[], bool] | None = None,
) -> list[str]:
    """Every reason this process is not an attended operator terminal (empty = attended)."""
    env = os.environ if env is None else env
    reasons = []
    for name in UNATTENDED_ENV_MARKERS:
        if name in env:
            reasons.append(f"environment variable {name} is set")
    for name in sorted(env):
        if name.startswith(UNATTENDED_ENV_PREFIXES) and name not in UNATTENDED_ENV_MARKERS:
            reasons.append(f"environment variable {name} is set")
    for stream in streams if streams is not None else (sys.stdin, sys.stdout, sys.stderr):
        try:
            tty = bool(stream.isatty())
        except (AttributeError, ValueError, OSError):
            tty = False
        if not tty:
            reasons.append(f"{getattr(stream, 'name', 'a standard stream')} is not a terminal")
    reasons += playwright_debug_reasons(env)
    if not reasons:
        check = foreground or _is_foreground
        if not check():
            reasons.append("the process is not in the terminal's foreground process group")
    return reasons


def playwright_debug_reasons(env: Mapping[str, str]) -> list[str]:
    """Playwright debug logging prints ``fill()`` arguments, i.e. typed card values."""
    reasons = []
    debug = env.get("DEBUG", "")
    if "pw:" in debug or "*" in debug:
        reasons.append(
            "DEBUG enables Playwright logging, which would print typed values; unset DEBUG"
        )
    if "PWDEBUG" in env:
        reasons.append("PWDEBUG is set (Playwright inspector/logging); unset it")
    return reasons


def _is_foreground() -> bool:
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except (OSError, ValueError, AttributeError):
        return False


def require_attended_checkout(**kwargs: Any) -> None:
    reasons = unattended_reasons(**kwargs)
    if reasons:
        raise CheckoutAbort(
            "attended",
            "the checkout leg runs only in your own interactive terminal: " + "; ".join(reasons),
        )


# --- money -----------------------------------------------------------------

_SYMBOLS = {"US$": "USD", "€": "EUR", "£": "GBP"}
_DOLLAR_CURRENCIES = ("USD", "CAD", "AUD", "NZD", "SGD", "HKD")
_ISO = re.compile(r"\b([A-Z]{3})\b")
_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?![\d.,])", re.ASCII)
#: An accounting-style bracket before the amount means "not a plain charge".
_BRACKETED = re.compile(r"\(\s*(?:[A-Z]{3}|US\$|[$\u20ac\u00a3])?\s*\d")


@dataclass(frozen=True)
class Money:
    currency: str
    amount: Decimal

    def __str__(self) -> str:
        return f"{self.currency} {self.amount:.2f}"


class MoneyError(ValueError):
    pass


#: Signs are refused by Unicode category: every dash (``Pd``: ``-``, U+2010-2015,
#: U+FE63, U+FF0D, ...) and math symbol (``Sm``: ``+``, U+2212 minus, ...). These
#: sign-like characters fall outside both categories and are listed explicitly.
_EXTRA_SIGNS = ("\u2796", "\u02d7")  # HEAVY MINUS SIGN (So), MODIFIER LETTER MINUS (Sk)
_PREFIXED_DOLLAR = re.compile(r"([A-Za-z]+)\$")
# "CR"/"DR"/"CREDIT"/"DEBIT" must be refused glued to the amount ("12.34CR",
# "12.34CREDIT") as well as standalone. The other direction over-refuses on
# purpose: HK$/C$/A$/NT$… dollar prefixes all fail closed (see _PREFIXED_DOLLAR).
_CREDIT_MARK = re.compile(r"\b(?:CR|DR|CREDIT|DEBIT)\b|(?<=\d)(?:CR|DR|CREDIT|DEBIT)\b|%")


def _amount(text: str, *, allow_zero: bool = False) -> Decimal:
    if (
        any(unicodedata.category(ch) in ("Pd", "Sm") for ch in text)
        or any(sign in text for sign in _EXTRA_SIGNS)
        or _BRACKETED.search(text)
    ):
        raise MoneyError(f"refusing a signed or bracketed amount in {text!r}")
    if any(prefix != "US" for prefix in _PREFIXED_DOLLAR.findall(text)):
        raise MoneyError(f"refusing a dollar sign other than '$' or 'US$' in {text!r}")
    if _CREDIT_MARK.search(text):
        raise MoneyError(f"refusing a credit/percent-marked amount in {text!r}")
    if any(unicodedata.category(ch) == "Nd" and not ch.isascii() for ch in text):
        raise MoneyError(f"refusing non-ASCII digits in {text!r}")
    found = _AMOUNT.findall(text)
    if len(found) != 1:
        raise MoneyError(f"expected exactly one amount in {text!r}")
    whole, frac = found[0]
    try:
        value = Decimal(whole.replace(",", "") + (f".{frac}" if frac else ""))
    except InvalidOperation:
        raise MoneyError(f"unreadable amount in {text!r}") from None
    if frac and len(frac) > 2:
        raise MoneyError(f"more than two decimals in {text!r}")
    if value == 0 and not allow_zero:
        raise MoneyError(f"refusing a zero total in {text!r}")
    return value


def parse_approval(text: str) -> Money:
    """An operator approval: an ISO currency code and an amount, e.g. ``USD 123.45``."""
    text = text.strip()
    codes = _ISO.findall(text.upper())
    if len(codes) != 1 or codes[0] not in text:
        raise MoneyError(
            "an approval must name the currency code and the exact amount, e.g. 'USD 123.45'"
        )
    return Money(codes[0], _amount(text))


def parse_page_money(text: str, page_currency: str = "", *, allow_zero: bool = False) -> Money:
    """A total as the page shows it. A bare ``$`` needs the page's ISO currency indicator."""
    text = text.strip()
    codes = set(_ISO.findall(text))
    indicator = page_currency.strip().upper()
    if indicator and not re.fullmatch(r"[A-Z]{3}", indicator):
        raise MoneyError(f"unreadable currency indicator {page_currency!r}")
    for symbol, code in _SYMBOLS.items():
        if symbol in text:
            codes.add(code)
    if not codes and "$" in text:
        if indicator not in _DOLLAR_CURRENCIES:
            raise MoneyError(f"'$' total {text!r} with no dollar currency indicator")
        codes.add(indicator)
    if indicator:
        codes.add(indicator)
    if len(codes) != 1:
        raise MoneyError(f"cannot tell the currency of {text!r} (indicator {indicator!r})")
    return Money(codes.pop(), _amount(text, allow_zero=allow_zero))


# --- card file -------------------------------------------------------------

CARD_KEYS = ("KCT_CARD_NAME", "KCT_CARD_NUMBER", "KCT_CARD_EXPIRY", "KCT_CARD_CVC")
_SHARED_CARD_KEYS = tuple(key.removeprefix("KCT_") for key in CARD_KEYS)
_CARD_LINE = re.compile(
    r"(?:export\s+)?((?:KCT_)?(?:" + "|".join(_SHARED_CARD_KEYS) + r"))\s*=\s*(.*)"
)


class CardFileError(CheckoutAbort):
    def __init__(self, reason: str):
        super().__init__("card-file", reason)


def _inside_git_repo(path: Path) -> Path | None:
    for directory in (path.parent, *path.parent.parents):
        if (directory / ".git").exists():
            return directory
    return None


def check_card_file(path: Path, *, getuid: Callable[[], int] | None = None) -> Path:
    """Refuse a card file that could be shared, committed or swapped. Reads no content."""
    if getuid is None:
        getuid = getattr(os, "getuid", None)
        if getuid is None:
            raise CardFileError("a card file needs a POSIX system (owner and mode checks)")
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raise CardFileError("the card file path must be absolute")
    try:
        info = raw.lstat()
    except OSError:
        raise CardFileError(f"cannot stat card file {raw}") from None
    if stat.S_ISLNK(info.st_mode):
        raise CardFileError(f"card file {raw} is a symlink; point at the real file")
    if not stat.S_ISREG(info.st_mode):
        raise CardFileError(f"card file {raw} is not a regular file")
    if info.st_uid != getuid():
        raise CardFileError(f"card file {raw} is not owned by you")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise CardFileError(
            f"card file {raw} has mode {stat.S_IMODE(info.st_mode):03o}; run chmod 600 on it"
        )
    repo = _inside_git_repo(raw.resolve())
    if repo is not None:
        raise CardFileError(
            f"card file {raw} is inside the git repository {repo}; move it outside every "
            "repository (for example ~/.kct/card.env)"
        )
    return raw


class CardSecret:
    """Card fields; never shown by ``str``/``repr``/``format``, never pickled or serialised."""

    __slots__ = ("_values",)
    _values: dict[str, str]

    def __init__(self, values: Mapping[str, str]):
        object.__setattr__(self, "_values", dict(values))

    def reveal(self, key: str) -> str:
        return str(self._values.get(key, ""))

    def has(self, key: str) -> bool:
        return bool(self._values.get(key))

    def wipe(self) -> None:
        """Drop this object's references to the values.

        This does not erase them: Python strings are immutable, so the bytes
        stay in process memory until garbage-collected.
        """
        self._values.clear()

    def __repr__(self) -> str:
        return "CardSecret(<redacted>)"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    def __reduce__(self):  # pickling / copy
        raise TypeError("CardSecret cannot be serialised")

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("CardSecret is read-only")


def _luhn_ok(number: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(number)):
        digit = int(char)
        if index % 2:
            digit *= 2
            digit -= 9 if digit > 9 else 0
        total += digit
    return total % 10 == 0


def _parse_card_file(text: str) -> tuple[tuple[str, ...], dict[str, str]]:
    from ..parts.jlc_env import parse_env_text

    shared = {}
    legacy_lines = []
    for line in text.splitlines():
        match = _CARD_LINE.fullmatch(line.strip())
        if match:
            key, value = match.groups()
            if key in CARD_KEYS:
                legacy_lines.append(f"{key}={value}")
            else:
                shared[key] = value
    if shared and legacy_lines:
        raise CardFileError("card file mixes shared and legacy card fields")
    if legacy_lines:
        legacy = parse_env_text("\n".join(legacy_lines))
        return CARD_KEYS, {key: value.strip() for key, value in legacy.items()}

    # Shared files preserve literal punctuation and strip one matching pair of outer quotes.
    for key, value in shared.items():
        if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        shared[key] = value.strip()
    return _SHARED_CARD_KEYS, shared


def load_card(path: Path, *, getuid: Callable[[], int] | None = None) -> CardSecret:
    """Re-check and read the card file now (at the moment of use). Errors name keys only."""
    checked = check_card_file(path, getuid=getuid)
    try:
        text = checked.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise CardFileError(f"cannot read card file {checked}") from None
    file_keys, values = _parse_card_file(text)
    del text
    missing = [key for key in file_keys[:3] if not values.get(key)]
    if missing:
        raise CardFileError(f"card file {checked} is missing {', '.join(missing)}")
    _, number_key, expiry_key, cvc_key = file_keys
    number = values[number_key].replace(" ", "").replace("-", "")
    if not (number.isascii() and number.isdigit() and 12 <= len(number) <= 19 and _luhn_ok(number)):
        raise CardFileError(f"{number_key} in {checked} is not a valid card number")
    values[number_key] = number
    if not re.fullmatch(r"(0[1-9]|1[0-2])\s*/\s*(\d{2}|\d{4})", values[expiry_key]):
        raise CardFileError(f"{expiry_key} in {checked} is not MM/YY")
    cvc = values.get(cvc_key, "")
    if cvc and not re.fullmatch(r"\d{3,4}", cvc):
        raise CardFileError(f"{cvc_key} in {checked} is not 3 or 4 digits")
    return CardSecret(
        {key: values.get(source, "") for key, source in zip(CARD_KEYS, file_keys, strict=True)}
    )


# --- checkout run ----------------------------------------------------------


@dataclass(frozen=True)
class Approval:
    """``--approve-total`` (``total`` set) or ``--auto`` (``total`` None: type it at the prompt)."""

    total: Money | None = None

    @property
    def mode(self) -> str:
        return "approve-total" if self.total is not None else "auto"


@dataclass(frozen=True)
class SupplementQuote:
    line: SupplementLine
    catalog_id: str
    original: Money
    final: Money
    due: Money

    def as_dict(self) -> dict[str, str]:
        return {
            "preorder_line": self.line.reference,
            "payment_key": self.line.payment_key,
            "catalog_id": self.catalog_id,
            "original_quote": str(self.original),
            "final_quote": str(self.final),
            "supplement_due": str(self.due),
        }


@dataclass
class CheckoutResult:
    state: str  # reported | rehearsed | ordered
    plan_sha256: str
    approved_total: str
    order_id: str = ""
    charged_total: str = ""
    payment_method: str = "saved"
    steps: list[dict[str, Any]] = field(default_factory=list)
    supplement_quote: SupplementQuote | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "checkout_version": CHECKOUT_VERSION,
            "selectors_verified": False if self.supplement_quote else CHECKOUT_SELECTORS_VERIFIED,
            "state": self.state,
            "plan_sha256": self.plan_sha256,
            "approved_total": self.approved_total,
            "order_id": self.order_id,
            "charged_total": self.charged_total,
            "payment_method": self.payment_method,
            "steps": list(self.steps),
            **(self.supplement_quote.as_dict() if self.supplement_quote else {}),
        }


class StepRun:
    """One attended leg's paced steps, URL checks and structured receipt entries.

    The PCB/PCBA checkout uses the module defaults. The parts purchase leg
    (:mod:`.jlc_parts_cart`) passes its own selector table, path prefixes and
    unverified flag, so both legs share this machinery instead of copying it.
    """

    def __init__(
        self,
        page: CheckoutPage,
        shots: Path,
        ask: Callable[[str], str],
        say: Callable[[str], None],
        sleep: Callable[[float], None],
        *,
        selectors: Mapping[str, str] = CHECKOUT_SELECTORS,
        prefixes: Sequence[str] = CHECKOUT_PATH_PREFIXES,
        verified: Callable[[], bool] | None = None,
    ):
        self.page = page
        self.ask = ask
        self.say = say
        self.sleep = sleep
        self.selectors = selectors
        self.prefixes = tuple(prefixes)
        self._verified = verified or (lambda: CHECKOUT_SELECTORS_VERIFIED)
        self.steps: list[dict[str, Any]] = []
        shots.mkdir(parents=True, exist_ok=True)

    def check_url(self, step: str, prefixes: Sequence[str] | None = None) -> None:
        parsed = urlparse(self.page.url)
        if parsed.scheme != "https" or parsed.netloc.lower() not in _HTTPS_AUTHORITIES:
            raise CheckoutAbort(step, "page left the allowed hosts")
        if any(parsed.path.startswith(p) for p in STILL_DISALLOWED):
            raise CheckoutAbort(step, "page is on a robots.txt-disallowed path")
        allowed = self.prefixes if prefixes is None else prefixes
        if not any(parsed.path.startswith(p) for p in allowed):
            raise CheckoutAbort(step, "page is not on an expected checkout path")

    def need(self, key: str) -> str:
        selector = self.selectors[key]
        if not self.page.exists(selector):
            raise CheckoutAbort(key, f"selector missing: {selector}")
        return selector

    def verified(self) -> bool:
        """Whether every selector of this leg has been confirmed on the live site."""
        return bool(self._verified())

    def confirm_unverified(self, step: str, expectation: str) -> None:
        if self.verified():
            return
        answer = self.ask(
            f"[unverified step: {step}] {expectation}\n"
            "Does the browser show exactly that? Type 'y' to continue, anything else stops: "
        )
        if answer.strip().lower() != "y":
            raise CheckoutAbort(step, "stopped by the operator at an unverified step")

    def step(self, name: str, action: Callable[[], dict[str, Any] | None]) -> dict[str, Any]:
        self.sleep(HUMAN_PACE_S)
        failure = ""
        try:
            self.check_url(name)
            detail = action() or {}
            self.page.wait_settled()
            self.check_url(name)
        except DriverAbort:
            raise
        except Exception:
            failure = "the page did not accept the step (details withheld to protect account data)"
        if failure:
            # Raised outside the except block, so the original exception (which
            # may quote a typed value) is not even attached as __context__.
            raise CheckoutAbort(name, failure)
        # Keep the receipt shape. A signed-in page can show contact or card details at any step.
        record = {"name": name, "screenshot": "", "detail": detail}
        self.steps.append(record)
        return detail

    def read_text(self, key: str) -> str:
        """Require one displayed field without putting its raw contents in diagnostics."""
        try:
            value = self.page.text(self.need(key)).strip()
            if value:
                return value
        except CheckoutAbort:
            raise
        except Exception:
            # DOM errors may contain page contents, including after a card was entered.
            pass
        raise CheckoutAbort(key, f"expected one readable, visible field for {key}")

    def read_total(self, key: str = "order_total", *, allow_zero: bool = False) -> Money:
        text = self.read_text(key)
        currency = ""
        if self.page.exists(self.selectors["currency"]):
            currency = self.read_text("currency")
        try:
            return parse_page_money(text, currency, allow_zero=allow_zero)
        except MoneyError:
            # Selectors are unverified. A misidentified total may contain personal details.
            pass
        raise CheckoutAbort(key, "unable to read a single amount and currency on the payment page")

    def supplement_quote(self, line: SupplementLine) -> SupplementQuote:
        """Read one visible obligation. Never choose a row by amount or by position."""
        self.check_url("supplement")
        try:
            lines = list(self.page.cart_text_rows(self.need("supplement_lines")))
            if lines != [line.reference]:
                raise CheckoutAbort(
                    "supplement", f"expected exactly pre-order line {line.reference}"
                )
            catalog = self.read_text("supplement_catalog")
            if catalog not in line.catalog_ids:
                raise CheckoutAbort(
                    "supplement", "the pre-order part does not match the signed plan"
                )
            old = self.read_total("supplement_estimate", allow_zero=True)
            final = self.read_total("supplement_final", allow_zero=True)
            due = self.read_total("supplement_due", allow_zero=True)
        except CheckoutAbort:
            raise
        except Exception:
            raise CheckoutAbort("supplement", "the factory quote could not be read") from None
        if len({old.currency, final.currency, due.currency}) != 1:
            raise CheckoutAbort(
                "supplement", "the original quote, final quote and balance use different currencies"
            )
        if due.amount and final.amount <= old.amount:
            raise CheckoutAbort("supplement", "the final quote does not show a price increase")
        return SupplementQuote(line, catalog, old, final, due)

    def verify_pcb_cart(self, pcb_cart: PcbCartBinding, step: str) -> dict[str, Any]:
        try:
            lines = self.page.pcb_cart_rows(CHECKOUT_SELECTORS["cart_items"])
        except Exception:
            # At final review this page may hold card fields. Withhold raw DOM errors.
            lines = ()
        if not lines:
            raise CheckoutAbort(step, "could not read a unique, visible PCB/PCBA cart")
        if len(lines) != 1:
            raise CheckoutAbort(
                step,
                f"checkout shows {len(lines)} line(s); expected exactly one visible PCB/PCBA line",
            )
        if lines[0] != (pcb_cart.upload_name, str(pcb_cart.quantity)):
            raise CheckoutAbort(
                step, "the Gerber filename or board quantity does not match the frozen plan"
            )
        return {"lines": 1, "gerber": pcb_cart.upload_name, "board_quantity": pcb_cart.quantity}

    def verify_supplement_checkout(self, quote: SupplementQuote, step: str) -> None:
        """Bind the entire payment cart and the visible quote to one pre-order line."""
        self.check_url(step)
        reference = quote.line.reference
        try:
            rows = [row.strip() for row in self.page.cart_text_rows(self.need("cart_items"))]
        except CheckoutAbort:
            raise
        except Exception:
            raise CheckoutAbort(step, "the complete checkout item list could not be read") from None
        if len(rows) != 1 or rows[0] not in {reference, f"Pre-order {reference}"}:
            raise CheckoutAbort(step, f"checkout must contain only pre-order line {reference}")
        if self.supplement_quote(quote.line) != quote:
            raise CheckoutAbort(step, "the pre-order line or quote changed on the payment page")

    def recheck_approval(self, approved: Money, quote: SupplementQuote | None) -> None:
        self.check_url("pay")
        if quote:
            self.verify_supplement_checkout(quote, "re-check-supplement")
        try:
            final = self.read_total()
        except CheckoutAbort:
            raise
        except Exception:
            raise CheckoutAbort(
                "re-check-total", "the final payment total could not be read"
            ) from None
        if final != approved:
            raise CheckoutAbort(
                "re-check-total",
                f"the total changed to {final} after {approved} was approved; nothing was paid",
            )


def check_not_ordered(
    ledger: OrderLedger,
    key: str,
    describe: Callable[[PlanStatus, OrderLedger], str] = describe_block,
) -> None:
    """Stop before anything is touched when this purchase is ordered or unresolved."""
    try:
        status = ledger.plan_status(key)
    except LedgerError as exc:
        raise CheckoutAbort("ledger", str(exc)) from None
    if status.state != "not-ordered":
        raise CheckoutAbort("ledger", describe(status, ledger))


def _approve_prompt(quoted: Money) -> str:
    return (
        f"To approve paying {quoted}, type that exact total (currency and amount); "
        "anything else stops: "
    )


def _approve(
    quoted: Money,
    approval: Approval,
    ask: Callable[[str], str],
    prompt: Callable[[Money], str],
) -> Money:
    """The approval as a :class:`Money` equal to ``quoted``, or a stop that records nothing."""
    if approval.total is None:
        typed = ask(prompt(quoted))
        try:
            approved = parse_approval(typed)
        except MoneyError:
            raise CheckoutAbort("approval", f"no approval given for {quoted}") from None
    else:
        approved = approval.total
    if approved != quoted:
        raise CheckoutAbort(
            "approval", f"the page total {quoted} does not match the approval {approved}"
        )
    return approved


def _payment_method(
    run: StepRun, page: CheckoutPage, *, card_file: Path | None, ask: Callable[[str], str]
) -> str:
    """``"saved"`` (the site's method, nothing typed) or ``"card-file"``."""
    if card_file is None:

        def saved() -> dict[str, Any]:
            selector = run.need("saved_payment_method")
            page.click(selector)
            if not page.value(selector).strip():
                raise CheckoutAbort("payment-method", "no saved payment method is selected")
            return {"method": "saved"}

        run.confirm_unverified("payment-method", "Your saved payment method is offered.")
        run.step("payment-method", saved)
        return "saved"

    check_card_file(card_file)  # fail before the page is touched, without reading it
    run.confirm_unverified("card-form", "The card form on jlcpcb.com is shown.")

    def fill_card() -> dict[str, Any]:
        card = load_card(card_file)
        try:
            for key, selector_key in (
                ("KCT_CARD_NAME", "card_name"),
                ("KCT_CARD_NUMBER", "card_number"),
                ("KCT_CARD_EXPIRY", "card_expiry"),
                ("KCT_CARD_CVC", "card_cvc"),
            ):
                if key == "KCT_CARD_CVC" and not card.has(key):
                    continue
                selector = run.need(selector_key)
                page.fill(selector, card.reveal(key))
            need_cvc = not card.has("KCT_CARD_CVC")
        finally:
            card.wipe()
            del card
        return {"method": "card-file", "cvc_typed_by_operator": need_cvc}

    detail = run.step("card-form", fill_card)
    if detail.get("cvc_typed_by_operator"):
        answer = ask(
            "Type the security code into the browser's card form yourself, then type "
            "'done' here (anything else stops): "
        )
        if answer.strip() != "done":
            raise CheckoutAbort("card-cvc", "stopped by the operator")
    return "card-file"


def _pay_once(
    run: StepRun,
    page: CheckoutPage,
    *,
    ledger: OrderLedger,
    key: str,
    approved: Money,
    ask: Callable[[str], str],
    kind: str,
    version: str,
    describe: Callable[[PlanStatus, OrderLedger], str],
    supplement_quote: SupplementQuote | None,
    verify_checkout: Callable[[], None] | None,
    verify_ledger: Callable[[], None] | None,
    **fields: Any,
) -> tuple[str, str]:
    """The one pay click, then the confirmation that may record ``ordered``.

    Returns ``(order_id, charged_total)``. Raises :class:`CheckoutAbort` before
    the click and :class:`PaymentUnconfirmed` for a click without a recognised
    confirmation; ``fields`` are added to each ledger event (the parts purchase
    names its lines there).
    """
    supplement = supplement_quote.line if supplement_quote else None
    payment_key = supplement.payment_key if supplement else key
    if supplement:
        fields.update(payment_key=payment_key, preorder_line=supplement.reference)
    run.confirm_unverified("pay", f"The pay button will charge {approved}.")
    # Re-read immediately before the click, after any operator pause.
    run.sleep(HUMAN_PACE_S)
    if verify_checkout is not None:
        verify_checkout()
    run.recheck_approval(approved, supplement_quote)
    pay_selector = run.need("pay_button")
    run.check_url("pay")

    try:
        with ledger.locked():
            # Re-check under the lock: another run may have paid since the start.
            status = ledger.plan_status(payment_key)
            if status.state != "not-ordered":
                raise CheckoutAbort("ledger", describe(status, ledger))
            if verify_ledger is not None:
                verify_ledger()
            ledger.append(
                "payment-attempted",
                key,
                kind=kind,
                approved_total=str(approved),
                driver_version=version,
                **fields,
            )
    except LedgerError as exc:
        raise CheckoutAbort("ledger", f"{exc}; nothing was paid") from None
    url_before_click = page.url

    def unconfirmed(reason: str) -> PaymentUnconfirmed:
        # "payment-attempted" is already on disk and blocks a re-run even if this fails.
        with contextlib.suppress(LedgerError):
            ledger.append(
                "payment-unconfirmed",
                key,
                kind=kind,
                approved_total=str(approved),
                step="confirmation",
                reason=reason,
                **fields,
            )
        if supplement:
            return PaymentUnconfirmed(
                "confirmation",
                f"Check your JLCPCB account by hand before trying again. Pre-order {supplement.reference} "
                f"(payment key {payment_key}) is unconfirmed. {reason}. No automatic retry.",
            )
        return PaymentUnconfirmed(
            "confirmation",
            f"{reason}. The order is NOT recorded as ordered. Check your JLCPCB account "
            "by hand before doing anything else; this tool will not retry the payment",
        )

    try:
        page.click(pay_selector)  # the one irreversible action; never repeated
        page.wait_settled()
    except Exception:
        raise unconfirmed("the pay click raised an error, so its effect is unknown") from None

    if page.url == url_before_click:
        raise unconfirmed("the page did not change after the pay click")
    parsed = urlparse(page.url)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() not in _HTTPS_AUTHORITIES
        or not any(parsed.path.startswith(p) for p in CONFIRMATION_PATH_PREFIXES)
    ):
        raise unconfirmed(f"the page after paying is not a confirmation page ({parsed.path})")
    try:
        visible_marker = getattr(page, "visible_marker", page.exists)
        if not visible_marker(run.selectors["order_confirmed"]):
            raise unconfirmed("the confirmation marker is missing or ambiguous")
        order_id = run.read_text("order_number")
        charged = run.read_total("charged_total")
    except DriverAbort as exc:
        if isinstance(exc, PaymentUnconfirmed):
            raise
        raise unconfirmed(f"the confirmation page could not be read ({exc.reason})") from None
    except Exception:
        raise unconfirmed("the confirmation page could not be read") from None
    if not ORDER_ID_PATTERN.fullmatch(order_id):
        raise unconfirmed("no well-formed order number on the confirmation page")
    if charged != approved:
        raise unconfirmed(f"the confirmation shows {charged}, not the approved {approved}")
    if supplement:
        try:
            confirmed_line = run.read_text("confirmed_supplement")
        except Exception:
            raise unconfirmed(
                "the factory confirmation does not identify the pre-order line"
            ) from None
        if confirmed_line != supplement.reference:
            raise unconfirmed(
                f"the factory confirmation does not identify pre-order line {supplement.reference}"
            )
    if not run.verified():
        try:
            answer = ask(
                f"[unverified step: confirmation] JLC shows a completed payment: order "
                f"{order_id}, charged {charged}.\nDoes the browser show exactly that? Type 'y' "
                "to record it as ordered, anything else records it as unconfirmed: "
            )
        except (EOFError, KeyboardInterrupt):
            raise unconfirmed(
                "operator input ended before the confirmation was acknowledged"
            ) from None
        if answer.strip().lower() != "y":
            raise unconfirmed("the operator did not confirm the confirmation page")
    try:
        ledger.append(
            "ordered",
            key,
            kind=kind,
            approved_total=str(approved),
            charged_total=str(charged),
            order_id=order_id,
            driver_version=version,
            **fields,
        )
    except LedgerError as exc:
        raise PaymentUnconfirmed(
            "ledger",
            f"JLC confirmed order {order_id} charged {charged}, but the ledger could not "
            f"record it ({exc}). Write that down; the earlier attempt record still blocks a "
            f"second payment for this purchase",
        ) from None
    run.steps.append({"name": "confirmation", "screenshot": "", "detail": {}})
    return order_id, str(charged)


_FIXED_FIELDS = frozenset(
    {"kind", "approved_total", "charged_total", "order_id", "driver_version", "step", "reason"}
)


def pay_for_cart(
    run: StepRun,
    page: CheckoutPage,
    *,
    ledger: OrderLedger,
    key: str,
    approval: Approval,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    pay: bool = False,
    card_file: Path | None = None,
    expected_cart_lines: int = 1,
    pcb_cart: PcbCartBinding | None = None,
    kind: str = "pcb-pcba",
    version: str | None = None,
    terms: str | None = None,
    open_expectation: str = "The saved cart is shown with a checkout button.",
    lines_expectation: str = "Checkout lists only this board's PCB/PCBA order.",
    approve_prompt: Callable[[Money], str] | None = None,
    describe: Callable[[PlanStatus, OrderLedger], str] = describe_block,
    fields: Mapping[str, Any] | None = None,
    verify_checkout: Callable[[], None] | None = None,
    verify_ledger: Callable[[], None] | None = None,
    supplement_quote: SupplementQuote | None = None,
) -> tuple[Money, str, str, str]:
    """From a saved cart to the approved total, then (only with ``pay``) one pay click.

    This is the whole of the checkout safety core after the cart exists, shared
    by the PCB/PCBA leg (:func:`run_checkout`) and the parts purchase leg
    (:mod:`.jlc_parts_cart`). ``key`` is the purchase's ledger identity, ``kind``
    its ledger ``kind``, and ``fields`` any extra ledger fields. When provided,
    ``verify_checkout`` verifies the live cart against the caller's frozen order
    on entry and again at the pay button, including for a rehearsal.
    ``verify_ledger`` checks related purchases under the lock before an attempt. Returns
    ``(approved, order_id, charged_total, payment_method)`` with ``order_id``
    empty for a rehearsal. Raises :class:`CheckoutAbort` for any stop before
    the pay click and :class:`PaymentUnconfirmed` for a click without a
    recognised confirmation.
    """
    if set(fields or ()) & _FIXED_FIELDS:
        raise CheckoutAbort("ledger", "refusing ledger fields that name the purchase itself")
    if set(fields or ()) - {"parts", "for_plan_sha256"}:
        raise CheckoutAbort("ledger", "refusing ledger fields the order ledger does not take")
    extra = dict(fields or {})

    def check_cart(step: str) -> dict[str, Any]:
        if pcb_cart is not None:
            return run.verify_pcb_cart(pcb_cart, step)
        if verify_checkout is None:
            raise CheckoutAbort(step, "checkout has no frozen cart identity")
        verify_checkout()
        return {"lines": expected_cart_lines}

    def verify_final_cart() -> None:
        check_cart("re-check-cart")

    if supplement_quote:
        supplement = supplement_quote.line
        run.confirm_unverified(
            "open-checkout",
            f"The checkout button applies only to pre-order line {supplement.reference}.",
        )
        run.step("open-checkout", lambda: page.click(run.need("supplement_checkout")))
        run.confirm_unverified(
            "cart-lines",
            f"The payment page lists only {supplement.reference} and its original and final quotes.",
        )
        run.verify_supplement_checkout(supplement_quote, "cart-lines")
    else:
        run.confirm_unverified("open-checkout", open_expectation)
        if pcb_cart is not None:
            run.step("saved-cart-lines", lambda: check_cart("saved-cart-lines"))
        if pcb_cart is None and verify_checkout is None:
            raise CheckoutAbort("cart-lines", "checkout has no frozen cart identity")
        run.step("open-checkout", lambda: page.click(run.need("checkout_button")))
        run.confirm_unverified("cart-lines", lines_expectation)
        run.step("cart-lines", lambda: check_cart("cart-lines"))

    method = _payment_method(run, page, card_file=card_file, ask=ask)

    run.confirm_unverified(
        "read-total", "The final total (with shipping, tax, fees and coupons) is shown."
    )
    totals: list[Money] = []

    def read_quote() -> dict[str, Any]:
        totals.append(run.read_total())
        return {"total": str(totals[0])}

    run.step("read-total", read_quote)
    quoted = totals[0]
    if supplement_quote and quoted.currency != supplement_quote.due.currency:
        raise CheckoutAbort(
            "read-total",
            f"the supplement due is {supplement_quote.due} but the payment page shows {quoted}",
        )
    say(f"Final total on the payment step: {quoted}")
    say(JLC_TERMS if terms is None else terms)

    approved = _approve(quoted, approval, ask, approve_prompt or _approve_prompt)
    if not pay:
        if not supplement_quote:
            run.step("re-check-cart", lambda: check_cart("re-check-cart"))
        run.recheck_approval(approved, supplement_quote)
        run.need("pay_button")  # a rehearsal reaches the pay button, and stops there
        say(
            f"REHEARSAL: stopped before the pay button with {approved} approved. "
            "Nothing was paid. Re-run with --pay to pay."
        )
        return approved, "", "", method

    order_id, charged = _pay_once(
        run,
        page,
        ledger=ledger,
        key=key,
        approved=approved,
        ask=ask,
        kind=kind,
        version=CHECKOUT_VERSION if version is None else version,
        describe=describe,
        verify_checkout=None if supplement_quote else verify_final_cart,
        verify_ledger=verify_ledger,
        supplement_quote=supplement_quote,
        **extra,
    )
    return approved, order_id, charged, method


def run_checkout(
    page: CheckoutPage,
    *,
    plan_sha256: str,
    approval: Approval | None,
    ledger: OrderLedger,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    shots_dir: Path,
    pay: bool = False,
    card_file: Path | None = None,
    expected_cart_lines: int = 1,
    pcb_cart: PcbCartBinding | None = None,
    supplement: SupplementLine | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CheckoutResult:
    """From a saved PCB cart or existing pre-order to at most one approved pay click.

    With ``supplement`` and no approval, read the line's quote and stop on that page.

    Raises :class:`CheckoutAbort` for any stop before the pay click and
    :class:`PaymentUnconfirmed` for a click without a recognised confirmation.
    """
    require_attended_checkout()  # always; there is no parameter to skip it
    if approval is None and (supplement is None or pay or card_file is not None):
        raise CheckoutAbort("approval", "this payment needs approval of its exact final total")
    payment_key = supplement.payment_key if supplement else plan_sha256
    try:
        status = ledger.plan_status(payment_key)
    except LedgerError as exc:
        raise CheckoutAbort("ledger", str(exc)) from None
    if status.state != "not-ordered":
        reason = describe_block(status, ledger)
        if supplement:
            reason = f"Pre-order {supplement.reference} (payment key {payment_key}): {reason}"
        if supplement is not None and approval is None:
            say(reason)
        else:
            raise CheckoutAbort("ledger", reason)
    if supplement is None and (
        pcb_cart is None or pcb_cart.plan_sha256 != plan_sha256 or expected_cart_lines != 1
    ):
        raise CheckoutAbort(
            "saved-cart-binding", "expected one PCB/PCBA line bound to this frozen plan"
        )
    if supplement is not None and pcb_cart is not None:
        raise CheckoutAbort(
            "cart-binding", "a pre-order supplement and PCB order require separate checkouts"
        )
    start = ask("Attended checkout for this plan. Type 'checkout' to start (anything else stops): ")
    if start.strip() != "checkout":
        raise CheckoutAbort("start", "the operator did not start the checkout")

    # The supplement selectors have a separate outstanding live verification task.
    run = StepRun(
        page, Path(shots_dir), ask, say, sleep, verified=(lambda: False) if supplement else None
    )
    quote = None
    if supplement:
        run.confirm_unverified(
            "supplement-quote", f"The quote for pre-order line {supplement.reference} is open."
        )
        quote = run.supplement_quote(supplement)
        say(
            f"Pre-order {supplement.reference}, {quote.catalog_id}: original {quote.original}, "
            f"final {quote.final}, supplement due {quote.due}."
        )
        if not quote.due.amount or approval is None:
            say(JLC_TERMS)
            return CheckoutResult(
                "reported", plan_sha256, "", payment_method="", supplement_quote=quote
            )
    assert approval is not None
    approved, order_id, charged, method = pay_for_cart(
        run,
        page,
        ledger=ledger,
        key=plan_sha256,
        approval=approval,
        ask=ask,
        say=say,
        pay=pay,
        card_file=card_file,
        expected_cart_lines=expected_cart_lines,
        pcb_cart=pcb_cart,
        lines_expectation=(
            f"Checkout shows a single PCB/PCBA line for {pcb_cart.upload_name}, quantity {pcb_cart.quantity}."
            if pcb_cart
            else ""
        ),
        kind="preorder-supplement" if supplement else "pcb-pcba",
        supplement_quote=quote,
    )
    return CheckoutResult(
        "ordered" if order_id else "rehearsed",
        plan_sha256,
        str(approved),
        order_id,
        charged,
        method,
        run.steps,
        quote,
    )
