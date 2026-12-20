"""
Double-entry accounting engine.

A real general ledger that sits alongside the existing cash-basis Finance views.
Journal entries are auto-posted from business events so the books reconcile with
the rest of the ERP:

    invoice payment   →  DR Cash & Bank          CR Sales Revenue
    expense recorded  →  DR <expense account>    CR Cash & Bank
    payroll paid      →  DR Salaries & Wages      CR Cash & Bank
    depreciation      →  DR Depreciation Expense  CR Accumulated Depreciation
    purchase paid     →  DR Cost of Goods Sold    CR Cash & Bank

Recognition is **cash-basis** (revenue on payment, expense on record), matching
the Finance dashboard exactly — so the Income Statement built here equals the
dashboard's income/expense. Accountants can also post **manual** journal
entries (e.g. opening balances, accruals, adjustments).

Design notes
------------
* Every entry balances by construction (`post_entry` rejects an unbalanced set),
  so the Trial Balance always ties out and the Balance Sheet always balances
  (Assets = Liabilities + Equity + Net Income).
* Auto-posting is **idempotent** per (source_type, source_id): calling it twice
  for the same event (e.g. a re-run of payroll mark-paid) posts once.
* Corrections are made by **reversing** entries, never by deleting — the audit
  trail is preserved.
* All functions take an open connection and DO NOT commit; the calling endpoint
  owns the transaction.
"""
import sqlite3
from typing import Any, Dict, List, Optional, Tuple, cast

from utils import _now, _today, money


def clamp_posting_date(period_end: str) -> str:
    """Pull a period-end posting date back to today if it is in the future.

    Period-charge events (payroll, depreciation) are conceptually dated to the
    END of the period they cover. But when an operator runs them mid-period —
    e.g. pays this month's payroll on the 3rd, or runs the current month's
    depreciation before month-end — dating the journal entry to the (future)
    month-end pushes it outside the default "this month → today" GL / Trial
    Balance views, so the operator thinks "it didn't post".

    `min(period_end, today)` fixes that without distorting history:
      • A back-period run (April paid in June) keeps its own month-end —
        2026-04-30 is already < today, so it is returned unchanged.
      • A current-period run dated to a future month-end is pulled back to
        today, so it appears immediately in the default views.

    Accepts and returns a 'YYYY-MM-DD' string (the first 10 chars are used).
    """
    pe = (period_end or "")[:10]
    today = _today()
    if not pe:
        return today
    return min(pe, today)

# ── Stable system-account codes (seeded in migrations 104 + 120) ────────────
CASH         = "1000"   # Cash & Bank (functional currency — USD)
CASH_LBP     = "1010"   # Cash — LBP (foreign currency monetary item)
CASH_EUR     = "1020"   # Cash — EUR (foreign currency monetary item)
AR           = "1100"   # Accounts Receivable
INVENTORY    = "1200"   # Inventory (perpetual)
# A cost paid for a period that has not happened yet is an ASSET until it is
# used up. Quarterly rent paid in January buys February and March as well;
# charging the whole payment to January makes that month look bad and the next
# two look good for no business reason, and the two months of occupancy the
# business has already bought appear nowhere on the balance sheet.
PREPAID      = "1300"   # Prepaid Expenses (paid in advance, not yet incurred)
# Money handed to a supplier for goods that have not arrived is not an expense
# and not stock — it is a claim on that supplier, and it belongs on the balance
# sheet until the delivery turns it into inventory. Kept apart from 1300, which
# holds period costs bought forward (rent, insurance): mixing goods in transit
# into that balance makes both unreadable, and only one of them unwinds when a
# lorry arrives.
SUPPLIER_ADV = "1250"   # Advances to Suppliers (paid, goods not yet received)
EMPLOYEE_ADV = "1260"   # Advances to Employees (paid ahead of payday, recovered from it)
ACC_DEP      = "1510"   # Accumulated Depreciation (contra-asset)
FIXED_ASSET  = "1500"   # the cost of what the register tracks
AP           = "2000"   # Accounts Payable
REVENUE      = "4000"   # Sales Revenue (goods)
# Service revenue is kept apart from goods revenue so the income statement
# can answer "what did maintenance earn us". A part sold on a service job
# still credits 4000 — it is goods revenue whichever module rang it up;
# only the labour/callout charge credits this.
SERVICE_REVENUE = "4100"  # Service Revenue (labour, callouts, fees)
FX_GAIN      = "4910"   # Foreign Exchange Gain (other income)
COGS         = "5000"   # Cost of Goods Sold
# One VAT CONTROL account rather than separate payable/receivable ledgers.
# Output VAT credits it, input VAT debits it, so its balance is what is actually
# owed to (or reclaimable from) the authority — the same figure the VAT return
# reports as net_vat, which makes reconciling the two a single comparison.
VAT_CONTROL  = "2100"   # VAT Payable (net control account)
# Raising an invoice creates a claim on the customer, and the ledger has to show
# it: before this, an unpaid invoice existed nowhere in the books, so a business
# that had delivered $2,000 of goods and collected $100 reported total assets of
# $100. The missing $1,900 was tracked operationally (invoice `remaining`,
# client `outstanding`, the aging report) but never reached the general ledger,
# and the balance sheet understated the business by the whole receivable.
#
# Recognition stays CASH-BASIS, which is deliberate (see the module docstring).
# So the credit side of the receivable cannot be revenue yet — it is money owed
# TO the customer in goods already delivered but not yet earned in cash terms,
# which is a liability until the cash arrives:
#
#     invoice raised    DR 1100 Receivable      CR 2400 Deferred Revenue
#     payment received  DR 1000 Cash            CR 1100 Receivable
#                       DR 2400 Deferred Rev    CR 4000 Revenue (+ 2100 VAT)
#
# The balance sheet is then complete at every point, while the income statement
# and the VAT position move exactly as they did before.
DEFERRED_REV = "2400"   # Deferred Revenue (invoiced, not yet earned in cash)
RETAINED_EARNINGS = "3900"  # Retained Earnings (year-end closing target)
SALARIES     = "6000"   # Salaries & Wages
DEPRECIATION = "6300"   # Depreciation Expense
CASH_SHORT_OVER = "6910"  # Cash Short & Over (operating expense)
FX_LOSS      = "6920"   # Foreign Exchange Loss (other expense)
OTHER_EXPENSE = "6900"  # General & Other Expense
GAIN_DISPOSAL = "4920"  # sold an asset for more than its book value
LOSS_DISPOSAL = "6930"  # ...or for less


# One entry per currency that is not the functional one. A currency missing
# from here lands in the functional cash account, which is what happened to
# euro: accepted as tender, posted into the dollar account, and impossible to
# revalue afterwards without unpicking it from the dollars.
_CASH_ROLE_BY_CURRENCY = {"LBP": "cash_lbp", "EUR": "cash_eur"}


def cash_account_for(db: sqlite3.Connection, currency: Optional[str]) -> str:
    """Return the Chart-of-Accounts code that should hold cash tendered in
    `currency`. Centralised so every module routes LBP to 1010 and USD to 1000
    consistently — otherwise mixing them silently in '1000 Cash & Bank' breaks
    IAS 21 (monetary items in a non-functional currency must be tracked and
    revalued at the spot rate). Unknown currencies fall back to USD."""
    cur = (currency or "").upper()
    role = _CASH_ROLE_BY_CURRENCY.get(cur, "cash")
    return code(db, role)

# Expense-category → ledger account code. Mirrors finance._VALID_EXPENSE_CATEGORIES.
CATEGORY_ACCOUNTS = {
    "Labour":        "6500",
    "Materials":     "6400",
    "Equipment":     "6600",
    "Transport":     "6700",
    "Subcontractor": "6800",
    "Permits":       "6870",
    "Purchase":      "5000",
    "Rent":          "6100",
    "Utilities":     "6200",
    "Salary":        "6000",
    "Subscription":  "6860",
    "Insurance":     "6850",
    "Depreciation":  "6300",
    "Other":         "6900",
}

ACCOUNT_TYPES   = ("Asset", "Liability", "Equity", "Income", "Expense")
# Statement placement + the sign convention used when summing balances.
_DEBIT_NORMAL   = {"Asset", "Expense"}      # balance = debit − credit
_CREDIT_NORMAL  = {"Liability", "Equity", "Income"}  # balance = credit − debit


# ── Account lookup ───────────────────────────────────────────────────────────
# ── Which account plays which part ───────────────────────────────────────────
# The constants above are this chart's answer. They are not everyone's: Lebanon's
# statutory plan puts customers in class 4 and cash in class 5, and the digits do
# not merely differ — 1 is equity there and assets here. So postings ask for the
# account that plays a ROLE and the tenant's chart says which one that is.
#
# The constants remain the DEFAULT answer, and a tenant with no mapping row gets
# them. That way an install whose migration has not run yet, or a role nobody
# has mapped, still posts to the account it always did instead of failing.
_ROLE_DEFAULTS = {
    "cash": CASH,                     "cash_lbp": CASH_LBP,
    "cash_eur": CASH_EUR,
    "bank": CASH,
    "receivable": AR,                 "inventory": INVENTORY,
    "prepaid": PREPAID,               "accumulated_dep": ACC_DEP,
    "supplier_advance": SUPPLIER_ADV,
    "employee_advance": EMPLOYEE_ADV,
    "payable": AP,                    "vat_control": VAT_CONTROL,
    "vat_input": VAT_CONTROL,         "vat_output": VAT_CONTROL,
    "deferred_revenue": DEFERRED_REV, "retained_earnings": RETAINED_EARNINGS,
    # Returns: money held for a customer, and damaged goods written off.
    "customer_credit": "2410",        "stock_loss": "6940",
    "revenue": REVENUE,               "service_revenue": SERVICE_REVENUE,
    # The default chart does not separate exempt turnover; the Lebanese one does.
    "revenue_exempt": REVENUE,        "service_revenue_exempt": SERVICE_REVENUE,
    "fx_gain": FX_GAIN,               "cogs": COGS,
    "salaries": SALARIES,             "depreciation": DEPRECIATION,
    "other_expense": OTHER_EXPENSE,   "cash_short_over": CASH_SHORT_OVER,
    "fx_loss": FX_LOSS,
    "fixed_asset": FIXED_ASSET,
    "gain_on_disposal": GAIN_DISPOSAL,
    "loss_on_disposal": LOSS_DISPOSAL,
}


def code(db: sqlite3.Connection, role: str) -> str:
    """The account code playing `role` in this tenant's chart.

    Deliberately uncached. Under schema-per-tenant a module-level cache would
    hand one customer another's mapping, and this is a primary-key lookup on a
    21-row table — the wrong thing to optimise.
    """
    try:
        row = db.execute(
            "SELECT code FROM account_roles WHERE role = ?", (role,)).fetchone()
        if row and row["code"]:
            return cast(str, row["code"])
    except Exception:
        # No such table yet on an install mid-upgrade. The default is right.
        pass
    try:
        return _ROLE_DEFAULTS[role]
    except KeyError:
        raise ValueError(f"Unknown account role {role!r}")


def account_id_for(db: sqlite3.Connection, code: str) -> int:
    row = db.execute("SELECT id FROM chart_of_accounts WHERE code=?", (code,)).fetchone()
    if not row:
        raise ValueError(f"Chart-of-accounts code {code!r} not found")
    return cast(int, row["id"])


def _col(row: Any, key: str, default: Any = None) -> Any:
    """Read a column that may be absent from this row — an older SELECT, or a
    tenant whose migration has not run. Absent reads as `default`."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def assert_postable(db: sqlite3.Connection, account_id: int, *,
                    allow_inactive: bool = False) -> None:
    """Refuse a line to an account that cannot carry one: retired, or a
    heading that exists to group its children. Every posting path lands
    here, the auto-posted ones included; the manual route used to be the
    only one that looked, and it looked at `is_active` alone.

    `allow_inactive` exists for exactly one caller: the chart cutover, whose
    whole job is to post the balance OFF a retired account onto its
    replacement. A heading is refused even then."""
    row = db.execute(
        "SELECT code, name, is_active, is_postable FROM chart_of_accounts WHERE id=?",
        (account_id,)).fetchone()
    if not row:
        raise ValueError(f"Chart-of-accounts account #{account_id} not found")
    if not allow_inactive and not int(_col(row, "is_active", 1) or 0):
        raise ValueError(f"Account {row['code']} — {row['name']} is inactive and cannot be posted to")
    if not int(_col(row, "is_postable", 1) if _col(row, "is_postable", 1) is not None else 1):
        raise ValueError(f"Account {row['code']} — {row['name']} is a heading and cannot be posted to")


def expense_account_code(category: Optional[str],
                         db: Optional[sqlite3.Connection] = None) -> str:
    """Resolve an expense category to its ledger account.

    Precedence: the owner's per-category mapping (categories.account_code, set in
    Settings → Categories) → the built-in default map → Other Expense. The DB
    lookup is optional and best-effort so callers without a connection — or
    running against a pre-136b schema — fall back to the static map unchanged.
    """
    if db is not None and category:
        try:
            row = db.execute(
                "SELECT account_code FROM categories "
                "WHERE domain='expense' AND name=? AND archived_at IS NULL "
                "AND account_code IS NOT NULL AND account_code <> '' LIMIT 1",
                (category,),
            ).fetchone()
            if row and row["account_code"]:
                return cast(str, row["account_code"])
        except Exception:
            pass

    # The chart the tenant is actually on gets asked next. Lebanon's plan has
    # one "other external charges" where this one has rent, utilities and
    # transport separately, so its categories land differently.
    chosen = None
    if db is not None:
        try:
            import chart_lebanon
            if code(db, "revenue") == chart_lebanon.ROLES["revenue"]:
                chosen = chart_lebanon.CATEGORY_ACCOUNTS.get(category or "")
        except Exception:
            chosen = None
    chosen = chosen or CATEGORY_ACCOUNTS.get(category or "", OTHER_EXPENSE)

    # Whatever was chosen, it has to be an account this chart actually has.
    # Otherwise an expense lands on a retired account from a chart the business
    # left, which is exactly the drift this is meant to prevent — and it does
    # so silently, because both sides of the entry post consistently.
    if db is not None:
        try:
            live = db.execute(
                "SELECT 1 FROM chart_of_accounts WHERE code=? AND is_active=1",
                (chosen,)).fetchone()
            if not live:
                return code(db, "other_expense")
        except Exception:
            pass
    return chosen


# ── Posting ──────────────────────────────────────────────────────────────────
def source_entry(db: sqlite3.Connection, source_type: str,
                 source_id: Optional[int]) -> Optional[Any]:
    """Return the live (non-reversed) journal entry for a source event, if any."""
    return db.execute(
        "SELECT * FROM journal_entries "
        "WHERE source_type=? AND source_id=? AND status='posted' AND reversed_by IS NULL",
        (source_type, source_id),
    ).fetchone()


def _default_branch_id(db: sqlite3.Connection) -> Optional[int]:
    row = db.execute("SELECT id FROM warehouses WHERE is_default=1 LIMIT 1").fetchone()
    return row["id"] if row else None


def post_entry(db: sqlite3.Connection, *, entry_date: str, memo: str,
               lines: List[Dict[str, Any]],
               source_type: Optional[str] = None,
               source_id: Optional[int] = None,
               created_by: Optional[str] = None, status: str = "posted",
               branch_id: Optional[int] = None,
               allow_inactive: bool = False) -> Optional[int]:
    """Create one balanced journal entry. `lines` is a list of dicts, each with
    an account (`code` or `account_id`), and a `debit` or `credit` amount, plus
    an optional `memo`.

    `branch_id` tags the entry with the branch it belongs to (branch ==
    warehouse) so the GL can be made branch-aware. When omitted it falls back to
    the company default branch, so an entry is never left untagged.

    Idempotent for source-backed events: if a live entry already exists for
    (source_type, source_id) it is returned unchanged. Returns the entry id.
    Raises ValueError if the lines don't balance.
    """
    # Idempotency guard for auto-posted events (manual entries always insert).
    if source_id is not None and source_type not in (None, "manual"):
        existing = source_entry(db, source_type, source_id)
        if existing:
            return cast(int, existing["id"])

    norm = []
    total_debit = total_credit = 0.0
    for ln in lines:
        acct_id = ln.get("account_id")
        if acct_id is None:
            acct_id = account_id_for(db, ln["code"])
        assert_postable(db, acct_id, allow_inactive=allow_inactive)
        debit  = money(ln.get("debit") or 0)
        credit = money(ln.get("credit") or 0)
        if debit < 0 or credit < 0:
            raise ValueError("Journal line amounts cannot be negative")
        if debit > 0 and credit > 0:
            raise ValueError("A journal line cannot have both a debit and a credit")
        if debit == 0 and credit == 0:
            continue   # skip empty lines
        norm.append((acct_id, debit, credit, ln.get("memo")))
        total_debit  += debit
        total_credit += credit

    total_debit  = money(total_debit)
    total_credit = money(total_credit)
    if not norm:
        raise ValueError("A journal entry needs at least one non-zero line")
    if abs(total_debit - total_credit) > 0.005:
        raise ValueError(
            f"Journal entry is not balanced: debits {total_debit} ≠ credits {total_credit}"
        )

    now = _now()
    if branch_id is None:
        branch_id = _default_branch_id(db)
    cur = db.execute(
        "INSERT INTO journal_entries "
        "(entry_number, entry_date, memo, source_type, source_id, status, "
        " total_debit, total_credit, created_by, created_at, branch_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (None, entry_date[:10], memo, source_type, source_id, status,
         total_debit, total_credit, created_by, now, branch_id),
    )
    je_id = cur.lastrowid
    db.execute("UPDATE journal_entries SET entry_number=? WHERE id=?",
               (f"JE-{entry_date[:4]}-{je_id:05d}", je_id))
    for i, (acct_id, debit, credit, lmemo) in enumerate(norm, start=1):
        db.execute(
            "INSERT INTO journal_entry_lines "
            "(journal_entry_id, account_id, debit, credit, memo, line_no) "
            "VALUES (?,?,?,?,?,?)",
            (je_id, acct_id, debit, credit, lmemo, i),
        )
    return je_id


def live_revenue_account(db: sqlite3.Connection, acct: Optional[str]) -> str:
    """The revenue account a line names, or where that revenue lives now.

    A line raised before a chart switch still names the account of the chart
    it was raised on (4000, 4100), which the switch retired. Posting to it is
    refused, so paying or returning such a line used to fail outright. A
    retired or missing account is followed to the role that replaced it ---
    labour to service revenue, anything else to sales --- while an account
    that is still live is respected exactly as named."""
    if acct:
        row = db.execute(
            "SELECT is_active, is_postable FROM chart_of_accounts WHERE code = ?",
            (acct,)).fetchone()
        if row and int(_col(row, "is_active", 1) or 0)                 and int(_col(row, "is_postable", 1) if _col(row, "is_postable", 1) is not None else 1):
            return acct
        if acct == _ROLE_DEFAULTS["service_revenue"]:
            return code(db, "service_revenue")
    return code(db, "revenue")


def revenue_split(db: sqlite3.Connection, invoice_id: Optional[int],
                  amount: float) -> List[Dict[str, Any]]:
    """The CREDIT side of a payment: revenue at net, plus the VAT collected.

    Revenue in this system is recognised on PAYMENT, not on invoicing, and a
    payment can be partial. So a $1,000 invoice that is 40% parts and 60%
    labour, paying $500, must credit $200 to goods and $300 to service.
    Allocating "service first" would overstate one account on every part-paid
    invoice and only come right at the end.

    VAT is carved out FIRST and credited to the VAT control account, because
    the tax was never income: it is collected on the authority's behalf and
    owed to them. Crediting it to revenue — which is what this did before —
    overstated turnover by the tax rate on every sale and left the liability
    off the balance sheet entirely. The VAT return was always computed from the
    invoice records rather than the ledger, so filings were unaffected; the
    error was confined to the P&L and balance sheet.

    The carve-out is PROPORTIONAL to the payment, for the same reason the
    revenue split is: half an invoice paid owes half its VAT.

    Lines are grouped by `invoice_items.revenue_account`; NULL means the
    default sales revenue account, so an invoice raised anywhere else in the
    system produces one credit to 4000 and behaves as it always has.

    A line that carried no VAT is turnover NOT subject to VAT. Where the chart
    keeps that apart (Lebanon: 7011 vs 7012, 7131 vs 7132) such a line is
    routed to the exempt account of its kind --- but only when it was headed
    for the default account of that kind. An account an accountant named on
    the line is respected as named. On the default chart the exempt role
    points at the same account, so the routing is invisible there.

    Rounding residue is added to the largest revenue bucket, so the credits sum
    to `amount` to the cent and the entry balances. Without that, a 1/3 split of
    an odd figure loses a cent and post_entry rejects the whole entry.
    """
    amount = money(amount or 0)

    # ── The VAT portion of THIS payment ──────────────────────────────────
    vat = 0.0
    try:
        inv = db.execute(
            "SELECT amount, tax_total FROM invoices WHERE id = ?",
            (invoice_id,)).fetchone()
        if inv:
            # What a credit note took back is no longer for sale, so the
            # basis is what the customer kept. Without this, paying the rest
            # of an invoice whose taxed line was returned would still carve
            # out VAT on it.
            ret = db.execute(
                "SELECT COALESCE(SUM(ri.net), 0) AS n, COALESCE(SUM(ri.tax_amount), 0) AS t "
                "  FROM sales_return_items ri JOIN sales_returns r ON r.id = ri.return_id "
                " WHERE r.invoice_id = ? AND r.voided_at IS NULL",
                (invoice_id,)).fetchone()
            total = float(inv["amount"] or 0) - float(ret["n"] or 0) - float(ret["t"] or 0)
            tax_total = float(inv["tax_total"] or 0) - float(ret["t"] or 0)
            if total > 0 and tax_total > 0:
                vat = money(amount * tax_total / total)
    except Exception:
        # A read failure must not stop the money being recognised. Falling back
        # to zero VAT reproduces the old behaviour rather than losing the entry.
        vat = 0.0

    net = money(amount - vat)

    goods, labour = code(db, "revenue"), code(db, "service_revenue")
    try:
        rows = db.execute(
            "SELECT COALESCE(revenue_account, ?) AS acct, "
            "       CASE WHEN COALESCE(tax_amount,0) > 0 THEN 1 ELSE 0 END AS taxed, "
            # `doc_discount` is the line's share of a discount on the whole
            # invoice --- part of the line's net like its own discount.
            "       SUM(COALESCE(quantity,0) * COALESCE(unit_price,0) "
            "           - COALESCE(discount,0) - COALESCE(doc_discount,0) "
            # ...less what credit notes took back off it.
            "           - COALESCE((SELECT SUM(ri.net) FROM sales_return_items ri "
            "                         JOIN sales_returns r ON r.id = ri.return_id "
            "                        WHERE ri.invoice_item_id = invoice_items.id "
            "                          AND r.voided_at IS NULL), 0)) AS net_gross "
            "FROM invoice_items WHERE invoice_id = ? GROUP BY 1, 2",
            (goods, invoice_id),
        ).fetchall()
    except Exception:
        # No invoice_items table on a very old install, or a read failure. One
        # line to the default account is the safe answer: the entry still
        # balances and the money is still recognised.
        rows = []

    exempt_of = {goods: code(db, "revenue_exempt"),
                 labour: code(db, "service_revenue_exempt")}
    merged: Dict[str, float] = {}
    for r in rows:
        acct = live_revenue_account(db, r["acct"] or goods)
        if not r["taxed"]:
            acct = exempt_of.get(acct, acct)
        merged[acct] = merged.get(acct, 0.0) + float(r["net_gross"] or 0)
    buckets: List[Tuple[str, float]] = [(a, g) for a, g in merged.items() if g > 0]
    total_net = sum(g for _, g in buckets)

    if len(buckets) <= 1 or total_net <= 0:
        lines: List[Dict[str, Any]] = [
            {"code": buckets[0][0] if buckets else code(db, "revenue"),
             "credit": net}]
    else:
        lines = [{"code": a, "credit": money(net * g / total_net)} for a, g in buckets]
        residue = money(net - sum(l["credit"] for l in lines))
        if residue:
            biggest = max(range(len(lines)), key=lambda i: lines[i]["credit"])
            lines[biggest]["credit"] = money(lines[biggest]["credit"] + residue)

    lines = [l for l in lines if l["credit"] > 0]
    if vat > 0:
        lines.append({"code": code(db, "vat_output"), "credit": vat,
                      "memo": "VAT collected"})
    return lines


def post_receivable(db: sqlite3.Connection, invoice_id: int, *,
                    invoice_number: str, amount: float, entry_date: str,
                    created_by: Optional[str] = None,
                    branch_id: Optional[int] = None) -> Optional[int]:
    """Book the claim created by raising an invoice.

        DR 1100 Accounts Receivable
          CR 2400 Deferred Revenue

    Idempotent through post_entry's (source_type, source_id) guard, so calling
    it twice for one invoice is a no-op rather than a double asset.

    A zero-value invoice posts nothing: post_entry rejects an all-zero entry,
    and there is no claim to record.
    """
    amount = money(amount or 0)
    if amount <= 0:
        return None
    return post_entry(
        db,
        entry_date=entry_date,
        memo=f"Invoice raised — {invoice_number}",
        lines=[
            {"code": code(db, "receivable"), "debit": amount,
             "memo": "Customer receivable"},
            {"code": code(db, "deferred_revenue"), "credit": amount,
             "memo": "Invoiced, not yet earned"},
        ],
        source_type="invoice", source_id=invoice_id,
        created_by=created_by, branch_id=branch_id,
    )


def has_receivable(db: sqlite3.Connection, invoice_id: Optional[int]) -> bool:
    """True when this invoice carries a LIVE receivable entry.

    This is what decides which shape a payment posts, and it is deliberately
    not a date check. Invoices raised before this change have no receivable to
    relieve, and POS sales never had one (a POS sale is settled at the till and
    posts its own cash entry). Both must keep posting the original
    cash-and-revenue pair, or a payment would credit a receivable that was
    never debited and the trial balance would drift.
    """
    return source_entry(db, "invoice", invoice_id) is not None


def payment_lines(db: sqlite3.Connection, invoice_id: Optional[int], *,
                  cash_code: str, amount: float,
                  method_memo: Optional[str] = None,
                  obligation: Optional[float] = None) -> List[Dict[str, Any]]:
    """The journal lines for one payment against an invoice.

    On an invoice carrying a receivable, a payment does two things at once:
    it converts the claim into cash, and it earns the revenue that was being
    held in deferred:

        DR Cash            CR 1100 Receivable
        DR 2400 Deferred   CR 4000/4100 Revenue (+ 2100 VAT)

    Without a receivable (legacy invoices, POS) it stays the original single
    movement, DR Cash CR Revenue, so nothing already in the books changes shape.

    `revenue_split` carves VAT out of the payment and allocates the rest across
    revenue accounts by line mix, exactly as before — VAT timing is untouched.

    `obligation` is what the payment relieves of the receivable, which differs
    from the cash received only on an invoice denominated in another currency:
    the claim was raised at the rate on the day it was recognised and has to be
    relieved at that same rate, or a balance is left behind that never clears.
    The difference between the two is a realised exchange gain or loss on the
    day the money arrived. Omitted, it equals the cash and the shape is exactly
    what it has always been.
    """
    amount = money(amount)
    obligation = money(amount if obligation is None else obligation)
    cash: Dict[str, Any] = {"code": cash_code, "debit": amount, "memo": method_memo}

    if not has_receivable(db, invoice_id):
        return [cash, *revenue_split(db, invoice_id, amount)]

    # Revenue is earned to the value the claim was carried at, because that is
    # what was put into deferred when the invoice was raised.
    lines: List[Dict[str, Any]] = [
        cash,
        {"code": code(db, "receivable"), "credit": obligation,
         "memo": "Receivable settled"},
        {"code": code(db, "deferred_revenue"), "debit": obligation,
         "memo": "Earned on receipt"},
        *revenue_split(db, invoice_id, obligation),
    ]

    fx = money(amount - obligation)
    if fx > 0:
        lines.append({"code": code(db, "fx_gain"), "credit": fx,
                      "memo": "Exchange gain on settlement"})
    elif fx < 0:
        lines.append({"code": code(db, "fx_loss"), "debit": -fx,
                      "memo": "Exchange loss on settlement"})
    return lines


def reverse_entry(db: sqlite3.Connection, je_id: int, *,
                  entry_date: Optional[str] = None,
                  memo: Optional[str] = None,
                  created_by: Optional[str] = None) -> Optional[int]:
    """Post a mirror entry that cancels `je_id` (debits↔credits) and links the
    two together. No-op (returns None) if already reversed or not posted."""
    je = db.execute("SELECT * FROM journal_entries WHERE id=?", (je_id,)).fetchone()
    if not je or je["status"] != "posted" or je["reversed_by"]:
        return None
    lines = db.execute(
        "SELECT account_id, debit, credit, memo FROM journal_entry_lines "
        "WHERE journal_entry_id=? ORDER BY line_no", (je_id,)
    ).fetchall()
    rev_lines = [
        {"account_id": l["account_id"], "debit": l["credit"], "credit": l["debit"],
         "memo": l["memo"]}
        for l in lines
    ]
    rev_id = post_entry(
        db,
        entry_date=(entry_date or _now())[:10],
        memo=memo or f"Reversal of {je['entry_number'] or je_id}",
        lines=rev_lines,
        source_type="reversal",
        source_id=je_id,
        created_by=created_by,
        # The mirror belongs to the branch the original was booked in. Left
        # to post_entry it took the company default, so every void moved
        # money between branch trial balances while the company total sat
        # at zero and nothing complained.
        branch_id=_col(je, "branch_id"),
        # A reversal must always be possible, even after an account on the
        # original has since been retired: it is the undo.
        allow_inactive=True,
    )
    db.execute("UPDATE journal_entries SET reverses_id=? WHERE id=?", (je_id, rev_id))
    db.execute("UPDATE journal_entries SET status='reversed', reversed_by=? WHERE id=?",
               (rev_id, je_id))
    return rev_id


def reclassify(db: sqlite3.Connection, je_id: int, *, from_account_id: int,
               to_account_id: int, amount: Optional[float] = None,
               entry_date: Optional[str] = None, reason: str = "",
               created_by: Optional[str] = None) -> int:
    """Move an amount posted to the wrong account onto the right one.

    A posted line is never edited: the books said what they said on that
    date, and the trial balance somebody printed has to stay true. Instead a
    balancing entry is posted --- the same amount, debit to the right account
    and credit to the wrong one (or the mirror, for a credit line) --- dated
    when the correction is made, linked back to the original through
    `reclassifies_id`, and carrying the accountant's reason as its memo. The
    balances end up where they belong and anyone reading either entry can see
    the other.

    Only the account moves. A wrong amount, party or tax is a document
    correction (void and recreate), not a ledger one. The amount may be a
    part of the line --- one line that mixed two costs --- but never more than
    what the line carries on that account.
    """
    je = db.execute("SELECT * FROM journal_entries WHERE id=?", (je_id,)).fetchone()
    if not je or je["status"] != "posted" or je["reversed_by"]:
        raise ValueError("Only a live posted entry can be reclassified.")
    if from_account_id == to_account_id:
        raise ValueError("Pick a different account to move the amount to.")
    on_account = db.execute(
        "SELECT COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c "
        "  FROM journal_entry_lines WHERE journal_entry_id=? AND account_id=?",
        (je_id, from_account_id)).fetchone()
    debit, credit = money(on_account["d"]), money(on_account["c"])
    if debit == 0 and credit == 0:
        raise ValueError("That account is not on this entry.")
    side_amount = money(debit - credit)          # >0 net debit, <0 net credit
    if side_amount == 0:
        raise ValueError("The account's debits and credits on this entry cancel out; nothing to move.")
    move = money(amount) if amount is not None else abs(side_amount)
    if move <= 0:
        raise ValueError("The amount to move must be positive.")
    if move > abs(side_amount) + 0.005:
        raise ValueError(f"Only {abs(side_amount):.2f} is on that account in this entry.")
    assert_postable(db, to_account_id)

    if side_amount > 0:      # the wrong account was debited: take it back, debit the right one
        lines = [{"account_id": to_account_id, "debit": move, "memo": reason or None},
                 {"account_id": from_account_id, "credit": move, "memo": reason or None}]
    else:                    # the wrong account was credited
        lines = [{"account_id": from_account_id, "debit": move, "memo": reason or None},
                 {"account_id": to_account_id, "credit": move, "memo": reason or None}]
    memo = f"Reclassification of {je['entry_number'] or je_id}" + (f": {reason}" if reason else "")
    new_id = post_entry(
        db, entry_date=(entry_date or _now())[:10], memo=memo, lines=lines,
        source_type="manual", created_by=created_by, branch_id=_col(je, "branch_id"))
    db.execute("UPDATE journal_entries SET reclassifies_id=? WHERE id=?", (je_id, new_id))
    return cast(int, new_id)


def reverse_source(db: sqlite3.Connection, source_type: str, source_id: int,
                   **kw: Any) -> Optional[int]:
    """Reverse the live entry for a business event (e.g. a voided expense or a
    deleted payment). Returns the reversal id, or None when nothing was posted."""
    je = source_entry(db, source_type, source_id)
    return reverse_entry(db, je["id"], **kw) if je else None


def redate_source(db: sqlite3.Connection, source_type: str, source_id: int,
                  new_date: str, *, reason: str,
                  created_by: Optional[str] = None) -> Optional[int]:
    """Move the live entry for a business event to another date.

    A posted entry is never edited. The original is reversed ON ITS OWN DATE,
    so the day it sat on nets to nothing, and an identical copy (same lines,
    accounts, branch and source) is posted on `new_date`. Both stay in the
    ledger, linked as reversal and original, so the move is visible to anyone
    reading it.

    The caller checks that both dates fall in open periods. Returns the new
    entry's id, or None when there is nothing to move (no live entry, or it is
    already on that date).
    """
    je = source_entry(db, source_type, source_id)
    if not je:
        return None
    old_date = str(je["entry_date"])[:10]
    if old_date == new_date[:10]:
        return None
    lines = db.execute(
        "SELECT account_id, debit, credit, memo FROM journal_entry_lines "
        "WHERE journal_entry_id=? ORDER BY line_no", (je["id"],)).fetchall()
    reverse_entry(db, je["id"], entry_date=old_date,
                  memo=f"{reason} — moved from {old_date} to {new_date[:10]}",
                  created_by=created_by)
    return post_entry(
        db, entry_date=new_date[:10], memo=je["memo"],
        lines=[{"account_id": ln["account_id"], "debit": ln["debit"],
                "credit": ln["credit"], "memo": ln["memo"]} for ln in lines],
        source_type=source_type, source_id=source_id,
        created_by=created_by, branch_id=_col(je, "branch_id"))


# ── Reports ────────────────────────────────────────────────────────────────
def _signed_balance(acct_type: str, debit: float, credit: float) -> float:
    """Net balance in the account's natural sign (positive = normal side)."""
    if acct_type in _DEBIT_NORMAL:
        return round(debit - credit, 2)
    return round(credit - debit, 2)


def trial_balance(db: sqlite3.Connection, as_of: Optional[str] = None,
                  branch_id: Optional[int] = None) -> Dict[str, Any]:
    """Debit/credit totals per account up to `as_of` (inclusive). Only posted
    entries count. Returns rows + grand totals (which always tie out).

    `branch_id` scopes the TB to one branch — it still balances because every
    journal entry is balanced AND tagged to a single branch."""
    cond = ["je.status != 'draft'"]
    params: List[Any] = []
    if as_of:
        cond.append("je.entry_date <= ?"); params.append(as_of[:10])
    if branch_id is not None:
        cond.append("je.branch_id = ?"); params.append(branch_id)
    where = " AND ".join(cond)
    # Filter lines INSIDE the join so excluded entries don't contribute to the
    # sums; the outer LEFT JOIN still keeps zero-activity accounts out via HAVING.
    rows = db.execute(
        f"""SELECT a.id, a.code, a.name, a.name_ar, a.type, a.normal_balance,
                   COALESCE(SUM(x.debit),0)  AS debit,
                   COALESCE(SUM(x.credit),0) AS credit
            FROM chart_of_accounts a
            LEFT JOIN (
                SELECT l.account_id, l.debit, l.credit
                FROM journal_entry_lines l
                JOIN journal_entries je ON je.id = l.journal_entry_id
                WHERE {where}
            ) x ON x.account_id = a.id
            GROUP BY a.id
            HAVING COALESCE(SUM(x.debit),0) <> 0 OR COALESCE(SUM(x.credit),0) <> 0
            ORDER BY a.code""",
        params,
    ).fetchall()
    out, td, tc = [], 0.0, 0.0
    for r in rows:
        debit, credit = round(float(r["debit"]), 2), round(float(r["credit"]), 2)
        # In a trial balance each account shows its balance on its NORMAL side,
        # so the net must be computed in the normal-balance sign — not the type
        # sign. For a contra account the two disagree (1510 Accumulated
        # Depreciation: type Asset, normal credit); using the type sign put its
        # balance in the wrong column and broke the TB tie-out.
        if r["normal_balance"] == "debit":
            bal = round(debit - credit, 2)
        else:
            bal = round(credit - debit, 2)
        dr = bal if r["normal_balance"] == "debit" else 0.0
        cr = bal if r["normal_balance"] == "credit" else 0.0
        # A negative natural balance flips sides.
        if bal < 0:
            dr, cr = (0.0, -bal) if r["normal_balance"] == "debit" else (-bal, 0.0)
        td += max(dr, 0); tc += max(cr, 0)
        out.append({"code": r["code"], "name": r["name"],
                    "name_ar": _col(r, "name_ar"), "type": r["type"],
                    "debit": round(max(dr, 0), 2), "credit": round(max(cr, 0), 2)})
    return {"rows": out, "total_debit": round(td, 2), "total_credit": round(tc, 2),
            "balanced": abs(td - tc) < 0.01, "as_of": as_of}


def _type_totals(db: sqlite3.Connection, start: Optional[str] = None,
                 end: Optional[str] = None,
                 exclude_closing: bool = False,
                 branch_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Per-account signed balances grouped for the financial statements.

    `exclude_closing` drops year-end closing entries — used by the Income
    Statement so a closed year still shows its real revenue/expenses (the
    closing entry only reclassifies them into Retained Earnings)."""
    # Include posted AND reversed entries (a reversed entry + its reversal net to
    # zero, so both must count); only drafts are dropped.
    cond = ["je.status != 'draft'"]
    params: List[Any] = []
    if exclude_closing:
        # Drop the year-end closing entry AND any entry that reverses one, so a
        # closed (or reopened) year's P&L still shows its real operating result.
        cond.append("je.source_type IS NOT 'closing'")
        cond.append("(je.reverses_id IS NULL OR je.reverses_id NOT IN "
                    "(SELECT id FROM journal_entries WHERE source_type='closing'))")
    if start:
        cond.append("je.entry_date >= ?"); params.append(start[:10])
    if end:
        cond.append("je.entry_date <= ?"); params.append(end[:10])
    if branch_id is not None:
        cond.append("je.branch_id = ?"); params.append(branch_id)
    where = " AND ".join(cond)
    # Filter lines INSIDE the join so excluded entries (out of range / closing)
    # don't contribute to the sums; the outer LEFT JOIN keeps zero accounts.
    rows = db.execute(
        f"""SELECT a.code, a.name, a.name_ar, a.type, a.subtype, a.normal_balance,
                   COALESCE(SUM(x.debit),0)  AS debit,
                   COALESCE(SUM(x.credit),0) AS credit
            FROM chart_of_accounts a
            LEFT JOIN (
                SELECT l.account_id, l.debit, l.credit
                FROM journal_entry_lines l
                JOIN journal_entries je ON je.id = l.journal_entry_id
                WHERE {where}
            ) x ON x.account_id = a.id
            GROUP BY a.id
            ORDER BY a.code""",
        params,
    ).fetchall()
    result = []
    for r in rows:
        bal = _signed_balance(r["type"], float(r["debit"]), float(r["credit"]))
        result.append({"code": r["code"], "name": r["name"],
                       "name_ar": _col(r, "name_ar"), "type": r["type"],
                       "subtype": r["subtype"], "balance": bal})
    return result


def income_statement(db: sqlite3.Connection, start: str, end: str,
                     branch_id: Optional[int] = None) -> Dict[str, Any]:
    """Revenue − expenses over a period (P&L). Excludes year-end closing
    entries so the operating result is shown even after the year is closed."""
    rows = _type_totals(db, start, end, exclude_closing=True, branch_id=branch_id)
    income   = [r for r in rows if r["type"] == "Income"  and r["balance"] != 0]
    expense  = [r for r in rows if r["type"] == "Expense" and r["balance"] != 0]
    total_income  = round(sum(r["balance"] for r in income), 2)
    total_expense = round(sum(r["balance"] for r in expense), 2)
    return {
        "start": start, "end": end,
        "income": income, "expense": expense,
        "total_income": total_income,
        "total_expense": total_expense,
        "net_income": round(total_income - total_expense, 2),
    }


def balance_sheet(db: sqlite3.Connection, as_of: str,
                  branch_id: Optional[int] = None) -> Dict[str, Any]:
    """Assets = Liabilities + Equity (incl. net income to date). Balances by
    construction because every journal entry balances — and stays balanced when
    scoped to one branch, since each entry is tagged to a single branch."""
    rows = _type_totals(db, None, as_of, branch_id=branch_id)
    assets      = [r for r in rows if r["type"] == "Asset"     and r["balance"] != 0]
    liabilities = [r for r in rows if r["type"] == "Liability" and r["balance"] != 0]
    equity      = [r for r in rows if r["type"] == "Equity"    and r["balance"] != 0]
    # Net income (all activity up to as_of) rolls into equity — we don't post
    # year-end closing entries, so surface it as a live equity line.
    net_income = round(
        sum(r["balance"] for r in rows if r["type"] == "Income")
        - sum(r["balance"] for r in rows if r["type"] == "Expense"), 2)

    total_assets      = round(sum(r["balance"] for r in assets), 2)
    total_liabilities = round(sum(r["balance"] for r in liabilities), 2)
    total_equity      = round(sum(r["balance"] for r in equity) + net_income, 2)
    return {
        "as_of": as_of,
        "assets": assets, "liabilities": liabilities, "equity": equity,
        "net_income": net_income,
        "total_assets": total_assets,
        "total_liabilities": total_liabilities,
        "total_equity": total_equity,
        "total_liabilities_equity": round(total_liabilities + total_equity, 2),
        "balanced": abs(total_assets - (total_liabilities + total_equity)) < 0.01,
    }


# ── Cash Flow Statement (GL-derived, direct method) ──────────────────────────
# Codes 1000–1099 are reserved for Cash & Bank in the seeded Chart of Accounts
# (1000 Cash & Bank, 1010 Cash — LBP). A user-added bank account placed in that
# range is treated as cash too. The statement explains the change in those
# accounts over a period and ALWAYS ties out: operating + investing + financing
# == closing − opening, because every journal entry balances, so the non-cash
# side of any cash-touching entry exactly equals −Δcash for that entry.

def _cash_account_ids(db: sqlite3.Connection) -> List[int]:
    """Which accounts ARE cash, for the cash-flow statement.

    Asked of the roles rather than of a code range. The range this used —
    everything from 1000 to 1099 — is the default chart's idea of where cash
    lives, and on Lebanon's plan cash is 5311/5312/5313 and the banks are 512.
    A statement that finds no cash accounts reports no cash: the whole
    statement came back zeroes on a chart it had never heard of.

    Every bank account the operator has created is included by its own ledger
    code, and so is anything filed underneath one of the money accounts, since
    a bank account is a child of the bank account in the tree.
    """
    codes = set()
    for role in ("cash", "cash_lbp", "cash_eur", "bank"):
        try:
            codes.add(code(db, role))
        except Exception:
            pass
    try:
        for r in db.execute(
            "SELECT account_code FROM bank_accounts "
            "WHERE account_code IS NOT NULL").fetchall():
            codes.add(r["account_code"])
    except sqlite3.Error:
        pass
    if not codes:
        return []

    ph = ",".join("?" * len(codes))
    args = sorted(codes)
    rows = db.execute(
        f"SELECT id FROM chart_of_accounts "
        f"WHERE code IN ({ph}) OR parent_code IN ({ph})",
        args + args).fetchall()
    return [r["id"] for r in rows]


def _cf_activity(acct_type: str, subtype: str) -> str:
    """Classify the NON-cash side of a cash-touching entry into one IAS-7
    activity. Account type/subtype is fixed, so each account maps to exactly
    one bucket."""
    sub = (subtype or "").lower()
    if acct_type == "Asset":
        # Fixed / long-term assets and their contra (accumulated depreciation,
        # which only surfaces here on a disposal) are investing; AR, inventory
        # and other current assets are operating working-capital movements.
        if "non-current" in sub or "fixed" in sub or "contra asset" in sub:
            return "investing"
        return "operating"
    if acct_type == "Equity":
        return "financing"
    if acct_type == "Liability":
        # Long-term borrowings are financing; payables / accruals are operating.
        if "non-current" in sub or "long" in sub or "loan" in sub:
            return "financing"
        return "operating"
    return "operating"   # Income / Expense


def _cash_balance(db: sqlite3.Connection, cash_ids: List[int], as_of: str,
                  op: str, branch_id: Optional[int] = None) -> float:
    if not cash_ids:
        return 0.0
    ph = ",".join("?" for _ in cash_ids)
    bc = " AND je.branch_id = ?" if branch_id is not None else ""
    bp = [branch_id] if branch_id is not None else []
    r = db.execute(
        f"SELECT COALESCE(SUM(l.debit),0) d, COALESCE(SUM(l.credit),0) c "
        f"FROM journal_entry_lines l JOIN journal_entries je ON je.id=l.journal_entry_id "
        f"WHERE je.status != 'draft' AND l.account_id IN ({ph}) AND je.entry_date {op} ?{bc}",
        (*cash_ids, as_of[:10], *bp),
    ).fetchone()
    return round(float(r["d"]) - float(r["c"]), 2)


def cash_flow_statement(db: sqlite3.Connection, start: str, end: str,
                        branch_id: Optional[int] = None) -> Dict[str, Any]:
    """Statement of cash flows over [start, end] (inclusive), derived directly
    from the GL. Cash movements are bucketed by the type of the account on the
    OTHER side of each cash-touching entry. Ties out by construction."""
    cash_ids = _cash_account_ids(db)
    opening = _cash_balance(db, cash_ids, start, "<", branch_id)
    closing = _cash_balance(db, cash_ids, end, "<=", branch_id)

    bc = " AND je.branch_id = ?" if branch_id is not None else ""
    bp = [branch_id] if branch_id is not None else []
    buckets: Dict[str, List[Dict[str, Any]]] = {"operating": [], "investing": [],
                                          "financing": []}
    if cash_ids:
        ph = ",".join("?" for _ in cash_ids)
        rows = db.execute(
            f"""SELECT a.code, a.name, a.name_ar, a.type, a.subtype,
                       COALESCE(SUM(l.debit),0)  AS debit,
                       COALESCE(SUM(l.credit),0) AS credit
                FROM journal_entry_lines l
                JOIN journal_entries je ON je.id = l.journal_entry_id
                JOIN chart_of_accounts a ON a.id = l.account_id
                WHERE je.status != 'draft'
                  AND je.entry_date >= ? AND je.entry_date <= ?{bc}
                  AND l.account_id NOT IN ({ph})
                  AND l.journal_entry_id IN (
                      SELECT journal_entry_id FROM journal_entry_lines
                      WHERE account_id IN ({ph})
                  )
                GROUP BY a.id
                ORDER BY a.code""",
            (start[:10], end[:10], *bp, *cash_ids, *cash_ids),
        ).fetchall()
        for r in rows:
            # Cash effect of this account = −(debit − credit) on its non-cash
            # lines, because the entry balances against cash.
            amount = round(-(float(r["debit"]) - float(r["credit"])), 2)
            if amount == 0:
                continue
            buckets[_cf_activity(r["type"], r["subtype"])].append(
                {"code": r["code"], "name": r["name"],
                 "name_ar": _col(r, "name_ar"), "amount": amount})

    def _section(name: str) -> Tuple[List[Dict[str, Any]], float]:
        items = buckets[name]
        return items, round(sum(i["amount"] for i in items), 2)

    operating, total_operating = _section("operating")
    investing, total_investing = _section("investing")
    financing, total_financing = _section("financing")
    net_change = round(total_operating + total_investing + total_financing, 2)

    return {
        "start": start, "end": end,
        "operating": operating, "total_operating": total_operating,
        "investing": investing, "total_investing": total_investing,
        "financing": financing, "total_financing": total_financing,
        "net_change": net_change,
        "opening_cash": opening,
        "closing_cash": closing,
        # Δcash from activities must reconcile opening→closing. Holds by
        # construction; surfaced so the UI can show a "balanced" check.
        "balanced": abs(net_change - round(closing - opening, 2)) < 0.01,
    }


def general_ledger(db: sqlite3.Connection, account_id: int,
                   start: Optional[str] = None, end: Optional[str] = None,
                   branch_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Transactions for one account with a running balance, plus the opening
    balance carried in from before `start`. `branch_id` scopes to one branch."""
    acct = db.execute("SELECT * FROM chart_of_accounts WHERE id=?", (account_id,)).fetchone()
    if not acct:
        return None
    sign = 1 if acct["type"] in _DEBIT_NORMAL else -1
    bc = " AND je.branch_id = ?" if branch_id is not None else ""

    opening = 0.0
    if start:
        o = db.execute(
            "SELECT COALESCE(SUM(l.debit),0) d, COALESCE(SUM(l.credit),0) c "
            "FROM journal_entry_lines l JOIN journal_entries je ON je.id=l.journal_entry_id "
            "WHERE l.account_id=? AND je.status != 'draft' AND je.entry_date < ?" + bc,
            (account_id, start[:10], *( [branch_id] if branch_id is not None else [] )),
        ).fetchone()
        opening = round((float(o["d"]) - float(o["c"])) * sign, 2)

    where = "l.account_id=? AND je.status != 'draft'" + bc
    params: List[Any] = [account_id] + (
        [branch_id] if branch_id is not None else [])
    if start:
        where += " AND je.entry_date >= ?"; params.append(start[:10])
    if end:
        where += " AND je.entry_date <= ?"; params.append(end[:10])
    lines = db.execute(
        f"""SELECT je.id AS je_id, je.entry_number, je.entry_date, je.memo,
                   je.source_type, l.debit, l.credit, l.memo AS line_memo
            FROM journal_entry_lines l
            JOIN journal_entries je ON je.id = l.journal_entry_id
            WHERE {where}
            ORDER BY je.entry_date, je.id, l.id""",
        params,
    ).fetchall()

    running = opening
    txns = []
    for l in lines:
        running = round(running + (float(l["debit"]) - float(l["credit"])) * sign, 2)
        txns.append({
            "journal_entry_id": l["je_id"], "entry_number": l["entry_number"],
            "date": l["entry_date"], "memo": l["line_memo"] or l["memo"],
            "source_type": l["source_type"],
            "debit": round(float(l["debit"]), 2), "credit": round(float(l["credit"]), 2),
            "balance": running,
        })
    return {
        "account": {"id": acct["id"], "code": acct["code"], "name": acct["name"],
                    "type": acct["type"], "normal_balance": acct["normal_balance"]},
        "opening_balance": opening,
        "transactions": txns,
        "closing_balance": running,
    }


# ── Financial-year closing ───────────────────────────────────────────────────


def is_year_closed(db: sqlite3.Connection, year: Any) -> bool:
    try:
        return bool(db.execute(
            "SELECT 1 FROM fiscal_years WHERE year=? AND status='closed'",
            (int(year),)).fetchone())
    except (sqlite3.OperationalError, TypeError, ValueError):
        return False


def closed_year_for_date(db: sqlite3.Connection,
                         date_str: Optional[str]) -> Optional[int]:
    """Return the year if `date_str` falls in a closed financial year, else None."""
    try:
        year = int(str(date_str)[:4])
    except (TypeError, ValueError):
        return None
    return year if is_year_closed(db, year) else None


def close_fiscal_year(db: sqlite3.Connection, year: Any,
                      created_by: Optional[str] = None) -> Dict[str, Any]:
    """Close a financial year: post a year-end closing entry that moves the
    year's net result into Retained Earnings, then mark the year closed (which
    locks all dated-in-year modifications). Returns the P&L summary."""
    year = int(year)
    if is_year_closed(db, year):
        raise ValueError(f"Financial year {year} is already closed.")
    start, end = f"{year:04d}-01-01", f"{year:04d}-12-31"
    rows = [r for r in _type_totals(db, start, end, exclude_closing=True)
            if r["type"] in ("Income", "Expense") and abs(r["balance"]) > 0.005]
    total_income  = round(sum(r["balance"] for r in rows if r["type"] == "Income"), 2)
    total_expense = round(sum(r["balance"] for r in rows if r["type"] == "Expense"), 2)
    net_income    = round(total_income - total_expense, 2)

    closing_id = None
    if rows:
        # Zero each income (credit-balance) and expense (debit-balance) account,
        # balancing the difference into Retained Earnings.
        lines = []
        for r in rows:
            if r["type"] == "Income":
                lines.append({"code": r["code"], "debit": r["balance"], "memo": "Year-end close"})
            else:
                lines.append({"code": r["code"], "credit": r["balance"], "memo": "Year-end close"})
        # Through the role, not the default chart's constant: on the Lebanese
        # chart retained earnings is 121 and 3900 is retired, so the constant
        # would have sent the year's result to an inactive account --- or,
        # with the postable check above, refused the close outright.
        retained = code(db, "retained_earnings")
        if net_income > 0:
            lines.append({"code": retained, "credit": net_income, "memo": f"Net income {year}"})
        elif net_income < 0:
            lines.append({"code": retained, "debit": -net_income, "memo": f"Net loss {year}"})
        closing_id = post_entry(
            db, entry_date=end, memo=f"Year-end closing — {year}", lines=lines,
            source_type="closing", source_id=year, created_by=created_by)

    db.execute(
        "INSERT INTO fiscal_years "
        "(year, status, total_income, total_expense, net_income, closing_entry_id, closed_at, closed_by) "
        "VALUES (?, 'closed', ?,?,?,?,?,?) "
        "ON CONFLICT(year) DO UPDATE SET status='closed', total_income=excluded.total_income, "
        " total_expense=excluded.total_expense, net_income=excluded.net_income, "
        " closing_entry_id=excluded.closing_entry_id, closed_at=excluded.closed_at, closed_by=excluded.closed_by",
        (year, total_income, total_expense, net_income, closing_id, _now(), created_by))
    return {"year": year, "total_income": total_income, "total_expense": total_expense,
            "net_income": net_income, "closing_entry_id": closing_id}


def reopen_fiscal_year(db: sqlite3.Connection, year: Any,
                       created_by: Optional[str] = None) -> Dict[str, Any]:
    """Reopen a closed year — reverses its closing entry and unlocks the year."""
    year = int(year)
    row = db.execute("SELECT * FROM fiscal_years WHERE year=? AND status='closed'",
                     (year,)).fetchone()
    if not row:
        raise ValueError(f"Financial year {year} is not closed.")
    if row["closing_entry_id"]:
        reverse_entry(db, row["closing_entry_id"],
                      memo=f"Reopen {year} — reverse year-end closing", created_by=created_by)
    db.execute(
        "UPDATE fiscal_years SET status='open', closed_at=NULL, closed_by=NULL, "
        " closing_entry_id=NULL WHERE year=?", (year,))
    return {"year": year, "status": "open"}


def bank_account_code(db: sqlite3.Connection,
                      bank_account_id: Optional[int] = None,
                      currency: Optional[str] = None) -> str:
    """The ledger account a bank movement belongs in.

    A named bank account carries its own code, so its balance can be reconciled
    against the statement the bank sends. Without one — an older payment, or a
    tenant that has not set any up — this falls back to the `bank` role, which
    is where every bank movement used to go.

    A bank account whose code has been RETIRED is given a live one first (see
    ensure_live_bank_account). Only posting paths reach here, so opening the
    account is part of the transaction that needs it.
    """
    if bank_account_id:
        live = ensure_live_bank_account(db, bank_account_id)
        if live:
            return live
    return code(db, "bank")


def open_bank_leaf(db: sqlite3.Connection, name: str, ccy: str) -> str:
    """Open a ledger account for a bank account, under the `bank` role's own
    heading (5121, 5122 under 512 on the Lebanese chart; 10001 under 1000 on
    the default one), and return its code."""
    parent = code(db, "bank")
    acct_code = None
    for n in range(1, 100):
        candidate = f"{parent}{n}"
        if not db.execute("SELECT 1 FROM chart_of_accounts WHERE code = ?",
                          (candidate,)).fetchone():
            acct_code = candidate
            break
    if acct_code is None:
        raise ValueError("No free account code under the bank heading.")
    parent_row = db.execute(
        "SELECT type, subtype, normal_balance FROM chart_of_accounts WHERE code = ?",
        (parent,)).fetchone()
    db.execute(
        "INSERT INTO chart_of_accounts "
        "(code, name, type, subtype, normal_balance, parent_code, is_system, "
        " is_active, is_postable, created_at) "
        "VALUES (?,?,?,?,?,?,0,1,1,?)",
        (acct_code, f"{name} ({ccy})",
         parent_row["type"] if parent_row else "Asset",
         parent_row["subtype"] if parent_row else "Current Asset",
         parent_row["normal_balance"] if parent_row else "debit",
         parent, _now()))
    return acct_code


def ensure_live_bank_account(db: sqlite3.Connection, bank_account_id: int) -> Optional[str]:
    """The bank account's ledger code, after making sure it can be posted to.

    A bank account set up while the business was on the default chart has a
    code under the default bank account (10001 under 1000). Switching to the
    Lebanese chart retires every default-chart account, that one included, and
    from then on every payment through the bank account was refused --- the
    ledger will not post to a retired account --- and the user saw a 500.

    Such a bank account gets a fresh code under the bank heading of the chart
    in use, exactly as a bank account created today would, and its record is
    pointed at it. No balance is moved: the chart switch already carried every
    retired account's balance across in its cutover entry. Returns None for an
    unknown bank account.
    """
    row = db.execute(
        "SELECT id, name, currency, account_code FROM bank_accounts WHERE id = ?",
        (bank_account_id,)).fetchone()
    if not row:
        return None
    current = row["account_code"]
    if current:
        acc = db.execute(
            "SELECT is_active, is_postable FROM chart_of_accounts WHERE code = ?",
            (current,)).fetchone()
        if acc and int(acc["is_active"] or 0) and int(_col(acc, "is_postable", 1) or 0):
            return cast(str, current)
    fresh = open_bank_leaf(db, row["name"] or "Bank", (row["currency"] or "USD").upper())
    db.execute("UPDATE bank_accounts SET account_code = ? WHERE id = ?",
               (fresh, bank_account_id))
    return fresh


def rehome_retired_bank_accounts(db: sqlite3.Connection) -> int:
    """Give every bank account still in use a live ledger code. Run at boot,
    so a tenant's bank accounts are right before anyone pays through them.
    Returns how many were moved."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='bank_accounts'").fetchone():
        return 0
    moved = 0
    for r in db.execute("SELECT id, account_code FROM bank_accounts "
                        "WHERE archived_at IS NULL").fetchall():
        if ensure_live_bank_account(db, r["id"]) != r["account_code"]:
            moved += 1
    return moved


# The ways money actually arrives. This is not decoration: on the till the
# METHOD decides whether the sale is settled, so the old catch-all — anything
# that is not the word "cash" is charged exactly — quietly meant that an
# unrecognised string was a payment in full. A sale sent with method "Later"
# and nothing tendered completed, marked itself Paid, and debited cash that
# never entered the drawer.
# "Bank" is here because money_account_for has always honoured it, not
# because a screen offers it. Deriving this list from the UI alone missed
# it and started refusing a spelling the system settles perfectly well.
PAYMENT_METHODS = ("Cash", "Bank Transfer", "Bank", "Cheque", "Card", "Other")

# Of those, the ones a terminal or a bank settles for the exact amount: nothing
# is counted into a drawer and no change is given. Everything else has to be
# handed over and counted, which is why it must be tendered.
# Kept in step with the routing list in money_account_for below — the two
# happen to coincide, and a test asserts they still do rather than trusting
# that they always will.
SETTLED_EXACTLY = ("Bank Transfer", "Bank", "Cheque", "Card")


def is_payment_method(value: Any) -> bool:
    """Is this a way money can arrive? Blank means the default, Cash."""
    if value is None or not str(value).strip():
        return True
    return str(value).strip().lower() in {m.lower() for m in PAYMENT_METHODS}


def settles_exactly(value: Any) -> bool:
    """Does this method deliver the exact amount without anything counted out?

    Note which way round this is. It answers yes only for the methods that
    genuinely do; anything unknown gets a no and is therefore made to tender,
    so a string nobody anticipated cannot pass as money received.
    """
    return str(value or "").strip().lower() in {m.lower() for m in SETTLED_EXACTLY}


def money_account_for(db: sqlite3.Connection, *,
                      method: Optional[str] = None,
                      currency: Optional[str] = None,
                      bank_account_id: Optional[int] = None) -> str:
    """Where money tendered by `method` in `currency` lands.

    One question asked in one place. Cash follows the currency — each has its
    own account so a balance in a currency that is not the functional one can be
    revalued without unpicking it from the rest. Anything settled through a bank
    follows the account it went through.
    """
    if bank_account_id:
        return bank_account_code(db, bank_account_id)
    if method and str(method).strip().lower() in ("bank transfer", "bank", "cheque", "card"):
        return code(db, "bank")
    return cash_account_for(db, currency)
