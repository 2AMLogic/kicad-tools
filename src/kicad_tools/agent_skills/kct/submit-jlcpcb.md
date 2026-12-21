---
name: submit-jlcpcb
invocation: /kct:submit-jlcpcb
suggestedModel: sonnet
description: Prepare a JLCPCB PCBA submission from a signed-off tapeout bundle — offline preflight, frozen plan, live stock gate, optional API upload and a review page. By default never checks out, pays or purchases parts and never sets "ordered"; the only exception is the opt-in, attended `--checkout` leg, which the operator runs in their own terminal and which pays only a total they approve exactly (a PCB/PCBA cart, a Parts Cart with `--buy-parts`, or an existing pre-order line with `--supplement-line`).
---

# Submit to JLCPCB (prepare; opt-in attended checkout)

Drives `kct submit-jlcpcb`, which composes the existing submission pieces
(`export/submission_plan.py`, `submission_review.py`, `manufacturers/jlc_upload.py`)
through `export/submission_workflow.py`. It prepares and verifies; by default a human places the order. The opt-in checkout leg (`--checkout`, issue #8935) is for the operator to run in their own terminal, never for an agent: see "Checkout leg" below.

## Arguments

**Arguments**: `$ARGUMENTS`

`$ARGUMENTS` is `<bundle> --board <pcb> --schematic <sch> [--quantity N] -o <new-dir> [--dry-run] [--inventory-covered C1,C2] [--upload --reviewer NAME]`. Default to `--dry-run` unless the human asked for the upload. An agent never passes `--checkout`, `--supplement-line`, `--auto`, `--approve-total`, `--pay`, `--card-file`, `--clear-unconfirmed-payment`, `--buy-parts`, `--buy-parts-list` or `--parts-attrition` (see "Hard limits").

## Steps

1. **Preflight (offline, before any network call).** Refuses on: a `manifest.json` file whose sha256/size no longer matches; no `tapeout.human_signoff` recorded in the manifest (record it with `kct tapeout-sign-off <bundle> --board <board.kicad_pcb> --readiness <readiness.json> --reviewer "<name>"`); no readiness receipt hash (`tapeout.readiness_sha256`); a board file whose sha256 differs from `tapeout.board_sha256`; a gerber zip that differs from the sha256 either sign-off bound. `tapeout.human_signoff` is only the *release for upload* (gates pass; these bytes may be previewed at the fab). `--dry-run`, `--guided` and `--website` up to the factory match work with it alone.
2. **Prepare + verify.** Layer count (board copper layers) and assembly sides (CPL `Layer` column) come from the board/bundle, never guessed; quantity is `--quantity`.
3. **Stock gate.** Live `refresh_inventory` at `per_board × quantity`. Every short line is listed with need vs stock; unknown stock blocks. Lines you hold in your JLC parts inventory are passed explicitly with `--inventory-covered C123,C456` and shown as covered; this is never inferred. When the order ledger (`~/.kct/orders/jlc-orders.jsonl`) records that a short line was already bought for this plan (the operator's `--buy-parts` run, below), the run prints the `--inventory-covered` to pass; the gate still waits for the operator to pass it.
4. **Optional API leg** (`--upload --reviewer NAME`, credentials in the environment, or `JLCPCB_*` keys in the project `.env`, which `submit-jlcpcb` loads without overriding the shell): uploads the exact Gerber bytes, fetches the audit preview and records the receipt in `upload-ledger.jsonl`. Refused when the stock gate is blocked.

Without JLC credentials the stock gate reads stock from LCSC's anonymous public API (`provenance.source` is `lcsc-anonymous`), which is enough for `--dry-run`, `--website` and `--guided`; `--upload` still requires the OpenAPI credentials. `--guided` runs whatever the stock gate says and prints the stock state beside the checklist; `--website` stays gated.
5. **Review page** under `<output>/review-page`, with distinct states prepared → stock-checked → uploaded. After the BOM upload, check JLCPCB's BOM page: **every line must be ticked**. The warning "Multiple lines in the BOM have been matched to the same part. Please check if the matching is correct." leaves every affected line **unticked**, and proceeding leaves those parts unfitted. It means two BOM lines share one LCSC part number — kct merges such lines (same footprint) since issue #9323; if you still see the warning, merge or fix the matching by hand before saving the cart.

```bash
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> \
    --quantity 5 -o <dir>-submit --dry-run
```

`--dry-run` runs steps 1–3 and 5 and never contacts the upload API or the website. Exit codes: 0 ok, 1 stock gate blocked, 2 refused (or checkout stopped before paying), 3 payment unconfirmed (check the account by hand).

## Hard limits

- Only the buyer may use the attended `--website --checkout` payment path (#8935). It accepts a saved PCB/PCBA cart, a separate parts purchase with `--buy-parts` (#9093), or one existing pre-order obligation named with `--supplement-line` (#9094). The buyer approves the exact final total and currency, including fees. Each payment covers one purchase. Monthly budgets, unattended runs, scheduled runs and batch checkout are prohibited.
- **Hard rules for agents (the checkout leg is the human's, never yours):**
  - Never run the checkout leg or the parts purchase (`--buy-parts`), in any form, including the rehearsal.
  - Never supply, suggest, compute or pre-fill an approval total (`--approve-total` or the typed `--auto` answer), for either cart. Only the human names a total, after reading it on JLC's page. Never choose what is bought (`--buy-parts-list`) or how many (`--parts-attrition`): the stock gate's short lines at exactly `need` are the default, and only the human widens that.
  - Never write, read, locate or ask for a card file or any card details, a session cookie or a password.
  - Never work around the attended check: no pty wrappers (`script`, `expect`, `unbuffer`), no environment scrubbing (`env -i`, unsetting variables), no calling `run_checkout` or other `jlc_payment` functions directly, no replacing them in Python. The check is a heuristic that stops accidental and routine automated use, **not a security boundary**: defeating it is possible, and doing so is forbidden.
  - Never set or claim an "ordered" state; hand the review page to the human. "ordered" is set only by the human, or by the checkout leg from JLC's confirmation page of a completed payment.
- The website driver is **attended only** (operator ruling on #8468): your own signed-in Chrome on a dedicated CDP profile, a TTY, you watching. Never run it headless, in CI or unattended; one action at a time, no retries.
- The driver never requests a robots.txt-disallowed path (`/api`, `/user-center/`, the `downloadNoMatchBomList` exports). You download the part-matching CSV yourself and hand it over. The single exception (operator ruling 2026-11-17 on #8935): the checkout leg may be on `/user-center/` and the cart host, only inside an attended session in which the operator approves the exact total of that order; `/api` and the exports stay forbidden.
- It will not save the cart until a second attestation exists: review the fab's gerber viewer / DFM result, then run `kct tapeout-sign-off <bundle> --board <pcb> --stage fab-review --reviewer "<name>"` and re-run `--website` (issue #8818).
- **Fab DFM attestation (advisory, issue #8841).** After uploading/previewing at the fab, run JLCDFM (its own login), write the per-category counts to a JSON file `{"<category>": {"danger": n, "warning": n, "good": n}}` (all 14 JLCDFM categories as snake_case, see `DFM_CATEGORY_RULES`, each with all three levels; a missing category or level is refused, never filled with zero), then `kct tapeout-sign-off <bundle> --board <pcb> --stage fab-dfm --dfm-counts <counts.json> --kct-report <kct-check.json> --reviewer "<name>"`. It records `tapeout.fab_dfm` in the manifest (never `readiness.json`) with kct's per-rule counts (`kct_counts`), the per-category kct counts (`kct_by_category`), and lists every category where the fab reports danger and no kct finding was assigned to that category. Saved findings are assigned to categories by the checker's own fab DFM parity table (`count_rule_ids`), including the trace/pad band and bend/junction distinctions, and every severity counts: a trace-band gap cannot clear `pad_spacing`, and a `tht_smd_spacing` warning clears `tht_to_smd`. The `kct check --output` report must carry a `pcb_sha256` equal to the board's and cover the whole board (otherwise refused): a report written with `--bbox`/`--refs`/`--nets` has already dropped its out-of-scope findings, so re-run `kct check` without those flags (issue #11788). It records only and never gates a new step, but a stale or malformed record makes `preflight` refuse: re-record it (or re-release the bundle) before the cart. **Order:** release sign-off → upload/preview → JLCDFM + `--stage fab-dfm` → `--stage fab-review` → cart; fab-dfm is recommended before fab-review but not required by it.
- Without `--checkout` it stops at the saved cart. "ordered" is then set only by the human operator after paying by hand, never by an agent.

## Website leg (optional, after step 3)

```bash
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> -o <out> \
    --website --thickness-mm 1.6 --outer-copper-oz 1 [--inner-copper-oz 1] [--has-tht] \
    --match-mapping mapping.json
```

Start Chrome yourself with `--remote-debugging-port=9222 --user-data-dir=<dedicated dir>` (Chrome 136+ refuses the default profile), sign in, open the quote page. The driver uploads the frozen gerbers, sets fields (aborting on any it cannot map exactly), enables PCBA, uploads BOM/CPL, then asks for the path of JLC's part-matching export (the CSV itself is requested mid-run). `--match-mapping` is not that CSV: it is a small JSON file giving the CSV's column schema (`SelectionMapping` fields: `reference`, `selected`, `selected_values`, `unselected_values`, `catalog_id`, `identity`), and it is supplied up front. Without `tapeout.fab_review_signoff` the run aborts after the factory match and before "save to cart" (`ABORTED at fab-review`): review the viewer, sign off with `--stage fab-review`, re-run. Any omitted, extra, substituted or unselected reference blocks the cart (`export/factory_selection.py`). The result is a second review page, `<out>/review-page-cart`. `--website` is refused with `--dry-run` (a dry run never touches the website); without `--upload` nothing goes to the API. Only one driver may hold a debug browser at a time: a lock in `~/.kct/locks` (`--lock-dir`) refuses a second run on the same `--cdp-port` until the first exits, or until the lock is two hours old or its process is dead.

**Kill switch:** `--guided` prints the same steps as a manual checklist, and any failed assertion drops into it. If JLC objects or restricts an account, disable the driver rather than patching it. Install the optional extra with `pip install 'kicad-tools[submit]'` for the CDP attach; `playwright install` is NOT needed (the driver attaches to your system Chrome over CDP). Selectors in `manufacturers/jlc_site_driver.py` are unverified against the live site until the first attended run.

## Checkout leg (opt-in, attended, operator only; issue #8935)

For a new PCB/PCBA order, the operator continues from the saved cart in their own terminal. For an existing pre-order, see [Pre-order supplements](#pre-order-supplements).

```bash
# First run: rehearsal. Goes to the approved total and stops BEFORE the pay button.
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> -o <out> \
    --website --thickness-mm 1.6 --outer-copper-oz 1 --match-mapping mapping.json \
    --checkout --auto
# Only after a clean rehearsal: pay. --approve-total names the exact total instead of typing it.
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> -o <out> \
    --website --thickness-mm 1.6 --outer-copper-oz 1 --match-mapping mapping.json \
    --checkout --approve-total 'USD 123.45' --pay
```

Each run drives the website leg again, so give the second run a fresh `-o` directory. The same frozen plan gives the Gerber upload the same `kct-<plan-sha256>.zip` filename and uses the same ledger key. The saved cart, checkout and final payment review must each show exactly one line with that complete filename and the frozen board quantity. If the rehearsal left a duplicate line, the driver stops at `saved-cart-lines`. Remove the duplicate in the browser before continuing.

- **Approval names the exact total.** `--auto` shows the final total (after the payment method is chosen, so shipping, tax, fees and coupons are in it) and you approve by typing that total back (`USD 123.45`; `y` is not an approval). `--approve-total` takes the currency code and amount up front. A total that differs by a cent, a different currency, or a total that changes between the quote and the pay click stops before paying, reports both numbers and records nothing. JLC's non-cancellable terms are shown before you approve.
- **Attended only (a heuristic, not a guarantee).** It stops unless stdin, stdout and stderr are an interactive terminal in the foreground, and stops when CI, scheduler (`INVOCATION_ID`, `JOURNAL_STREAM`), Loom (`LOOM_*`), agent-harness (`CLAUDECODE`, `CODEX_*`, `OPENCODE*`, `SQUAD_*`) or MCP (`MCP_*`, `KCT_MCP*`) environment markers are set, under pytest, or when Playwright debug logging (`DEBUG` with `pw:` or `*`, `PWDEBUG`) would print typed values. You also type `checkout` to start. No MCP tool or other kct command reaches it. This stops accidents and routine automation; it is not a security boundary (a pty wrapper with a scrubbed environment, or Python code replacing the check, gets past it). Run it yourself, from a plain terminal outside any agent session.
- **Payment method.** Checkout uses the saved site payment method by default. To supply a card, pass `--card-file PATH` with an absolute path to your own regular file, mode 600, outside every git repository. Symlinks are refused. Use `CARD_NAME`, `CARD_NUMBER`, `CARD_EXPIRY` (MM/YY) and optional `CARD_CVC`. If the security code is empty, you type it in the browser. The reader ignores `BILLING_*` fields. Existing files using `KCT_CARD_*` still work. To migrate one, remove `KCT_` from all its card field names together. Remove trailing comments or move them to separate lines first. Shared fields preserve literal punctuation, including `#`. kct reads the file at the fill step and types those fields only into the jlcpcb.com page. Card values stay out of output, logs, receipts, the ledger, error messages, the environment and process arguments. They travel to Chrome over CDP. After the fill, kct drops its references and Python reclaims the strings during garbage collection.
- **One pay click, never retried.** The total is re-read immediately before the click; the click itself is not bound to that read (Playwright cannot read and click atomically), so a few milliseconds separate them. `payment-attempted` is fsynced to the order ledger before the click. "ordered" is recorded only when the URL changed to a confirmation page showing the confirmation marker, a well-formed order number and a charged total equal to the approval, and you confirm that page. Anything else (a redirect, a timeout, a missing marker, a different charged total, your "no") is `payment-unconfirmed`, exit 3: check your JLCPCB account by hand. If you were not charged, record that with `--clear-unconfirmed-payment <plan-sha256>` (type `not charged`) before a new attempt.
- **Idempotent, as far as the ledger file goes.** The ledger is `~/.kct/orders/jlc-orders.jsonl` under your `$HOME`; no flag moves it. A plan already ordered, or with an unresolved attempt, stops before any click; it is checked at the start and again, under an exclusive file lock, immediately before the attempt is recorded, so two concurrent runs cannot both pay. Deleting the ledger, or running with a different `HOME`, removes this protection. It must stay owned by you and mode 600 (checked on every open).
- **Private payment records.** The ledger and receipt record the plan SHA-256, times, approved and charged totals, factory order number and the step and reason for an interrupted payment. The PCB receipt (`checkout-receipt.json`) goes to `~/.kct/orders/checkout/<plan>-<time>/` (mode 700). Checkout records structured steps only. Signed-in account pages can display contact details even before card entry.

**Unverified against the live site (stop and look at every step on first use).** Every checkout selector, the checkout and confirmation paths, the order-number pattern and the money formats in `manufacturers/jlc_payment.py` were written without a recorded page (#8629, #8478). While `CHECKOUT_SELECTORS_VERIFIED` is `False` the leg asks you to confirm the page before each step (open checkout, cart lines, payment method or card form, final total, pay) and the confirmation page after paying; anything but `y` stops before paying, or records the payment as unconfirmed after it. Card fields inside a third-party payment iframe are not handled (the leg aborts rather than type into another origin).

### Pre-order supplements

Open the existing pre-order line in the first tab of your signed-in, dedicated Chrome profile. Replace `PO-12345/1` below with its factory pre-order and line identifiers. To report the original quote, final quote and outstanding supplement, run this in your own terminal.

```bash
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> -o <out> \
  --website --checkout --supplement-line PO-12345/1 --match-mapping mapping.json
```

Supply the factory part-matching CSV when prompted. The command checks the bundle, fab-review sign-off and factory selection, then matches the pre-order component against the signed plan. A short stock observation can coexist with an outstanding pre-order. The supplement uses the existing line directly. The report stops before opening payment, including when the balance is zero.

To rehearse, add `--auto` and type the exact final total and currency shown after fees, or supply `--approve-total 'USD 5.25'` with the actual approved amount. Use a fresh output directory for each invocation. Add `--pay` to a separately approved paying run. The saved payment method and the protected `--card-file` use the same controls as PCB checkout. Quoted pre-order parts cannot be cancelled.

The buyer must confirm each unverified page. Both rehearsal and payment verify that the complete checkout contains only the named obligation. A changed line, part, quote, final charge or currency stops the run after approval. The factory confirmation must identify this line, give a valid order number and show the approved charge for the software to record it as ordered. The private receipt and ledger identify the pre-order line. Its payment key survives a new bundle or output directory. An uncertain click blocks a retry. Check the factory account and payment record by hand before taking further action. Live selector verification is tracked in #8478 and #9240.

## Parts purchase leg (opt-in, attended, operator only; issue #9093)

When the stock gate reports short lines, the buyer can rehearse or place a separate Parts Cart order. The buyer first signs the fab review of the released Gerber bundle and downloads the complete factory part-matching CSV from JLC by hand. Pass its column mapping with `--match-mapping`. At the prompt, enter the path to the downloaded CSV. Every reference and LCSC code must match the frozen plan, including parts already in stock. kct verifies this before opening the Parts Cart.

```bash
# Rehearse the parts order and inspect its total, including fees.
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> -o parts-rehearsal \
    --website --checkout --buy-parts --match-mapping mapping.json --auto

# In a fresh run, type the exact final currency and charge at the approval prompt.
kct submit-jlcpcb <dir> --board <pcb> --schematic <sch> -o parts-payment \
    --website --checkout --buy-parts --match-mapping mapping.json --auto --pay
```

- **What is bought.** Every line the stock gate reports `short` (never one whose stock is merely unknown), at the gate's `need` (`per_board × quantity`, or the catalog order minimum when that is larger) plus attrition: `--parts-attrition PCT` (0 to 100, default 0, rounded up), shown per line as `need 20 + attrition 2 = buy 22`. `--buy-parts-list C123,C456` buys exactly those catalog ids instead: they must be BOM lines of this plan (the quantity always comes from the plan, never a guess) and must not be in `--inventory-covered`, which is never bought. For each line, kct searches for its LCSC code, checks the displayed result, and types and reads back the requested quantity. After you confirm Add, kct rechecks the displayed code and quantity immediately before clicking. A missing, changed, or ambiguous field stops that line before it enters the cart. The saved Parts Cart, checkout and final payment review must each show exactly one readable row per requested LCSC code and quantity. A changed or ambiguous row stops the purchase.
- **One purchase per run.** The buyer approves the Parts Cart total for this purchase. PCB fabrication settings such as copper weight belong to the later PCB checkout. If stock, explicit inventory coverage or the order ledger leaves nothing to buy, kct reports the result without requesting the CSV or opening a cart.
- **Same rules as the checkout leg.** Attended only (you type `parts` to start). The Parts Cart subtotal is shown; the total on the payment step is what the approval must name exactly, compared again right before the single pay click. JLC's terms (in-stock and global-sourcing parts cannot be cancelled once paid) are printed inside the approval prompt. `ordered` is recorded only from the confirmation page; anything else is `payment-unconfirmed`, exit 3.
- **Unverified selectors.** Every Parts Cart selector in `manufacturers/jlc_parts_cart.py` (search, result, quantity, add to cart, cart, subtotal) is unverified against the live site (#8629, #8478), so the leg stops at each step and asks you to confirm the page before it acts.
- **Never twice.** The purchase has its own ledger identity (the plan and the lines bought) and its own `kind` (`parts_cart`), so it neither blocks nor is blocked by the PCB checkout of the same plan. A line already recorded ordered for this plan is not bought again, and an unresolved parts payment for this plan stops the leg until you have checked your account and cleared it (`--clear-unconfirmed-payment <purchase key>`, named in the message).
- **Then pass the covered ids.** After a confirmed order the run prints `next run: add --inventory-covered C123,...`, and every later run for the same bundle and quantity repeats it while the gate still lists a line the ledger says was ordered. Buying parts never marks them covered by itself: the gate waits for the operator to pass `--inventory-covered`.
- **Where it writes.** The receipt (`parts-cart-receipt.json`) goes to `~/.kct/orders/parts-cart/<plan>-<time>/` (mode 700).
