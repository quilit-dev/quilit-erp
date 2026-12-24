"""
Invoices — the financial document where payments are recorded.

Financial safety rules enforced here:
  • Once any payment is recorded, invoice amount and line items are LOCKED
    (only metadata — due_date, notes, client, project — can be edited).
  • Invoices with payments cannot be deleted; use PATCH /{id}/void instead.
  • Voided invoices are excluded from all financial totals but kept for audit.
  • Optimistic locking: every PUT includes the current version; a concurrent
    edit returns 409 Conflict so the user is told to refresh.
  • Payment idempotency: the frontend sends a UUID per submit; the server
    rejects exact duplicates (same key), preventing double-click double charges.
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import List, Optional
from database import get_db
from permissions import require_perm
from audit_log import log_action
from routers.promotions import apply_promotions_to_lines
from routers.finance import _check_period_locked
from routers.projects import bump_project_status
from approval_engine import evaluate_and_apply
from utils import _now, _today, get_tax_context, resolve_line_tax, money, notify, ArchiveMode, archive_clause
import accounting
import sale_reversal
import currency as currency_mod
import denomination
import branch_access
import line_items
import installments
import doc_discount
import returns
import invoice_stock
import sqlite3
import uuid
from datetime import datetime, timedelta

router = APIRouter()

def _col(row, key):
    """Read a column that may be absent from this row — an older SELECT, or a
    tenant whose migration has not run yet. Absent reads as None, which every
    caller here treats as "the company's own currency"."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _payment_total(db, invoice_id: int) -> float:
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) AS total FROM invoice_payments WHERE invoice_id = ?",
        (invoice_id,),
    ).fetchone()
    return float(row["total"])

def _derive_status(amount: float, total_paid: float, voided_at=None) -> str:
    if voided_at:
        return "Void"
    if total_paid <= 0:
        return "Unpaid"
    if total_paid >= amount - 0.001:
        return "Paid"
    return "Partial"

def _is_overdue(due_date: Optional[str], payment_status: str) -> bool:
    if payment_status in ("Paid", "Void") or not due_date:
        return False
    return due_date < _today()

# ── Pydantic models ───────────────────────────────────────────────────────
class InvoiceItemCreate(BaseModel):
    name:        str
    quantity:    float = 1
    unit_price:  float = 0
    # What the quantity counts: kg, pcs, m. Taken from the stock item when the
    # line is picked from stock (see line_items.unit_for); free text otherwise.
    unit:        Optional[str] = None
    # Per-line discount in functional currency. Optional — defaults to 0
    # for callers (and customers) that don't use line discounts. The pricing
    # engine subtracts it from the net before computing tax.
    discount:    float = 0
    # Which stock item this line came from, when it was picked rather than
    # typed. Carries the promotion lookup — matching on `name` instead would
    # silently misprice the moment an item is renamed.
    inventory_id: Optional[int] = None
    # True when `discount` was NOT set by a human — the form left it to the
    # promotion. The server then derives the amount itself and snapshots which
    # promotion produced it.
    #
    # This flag exists so an explicit zero is possible. Without it the server
    # cannot tell "no discount typed" from "deliberately zero", and a customer
    # who was told they get no discount would silently receive the promotion
    # anyway. Defaults True so older callers keep the previous behaviour.
    # Optional[bool] rather than bool: a client that sends an explicit null
    # (the mobile app serialising an absent value) should mean "not set",
    # not fail validation on a field it never knew about.
    discount_auto: Optional[bool] = True
    # The percentage the operator typed, when they typed one. `discount` stays
    # the authoritative MONEY figure — the ledger and every issued document
    # depend on it — and is computed from this when it is present.
    #
    # None means "the amount was given directly": every line written before this
    # existed is in that state, and those documents must keep their exact money
    # rather than have it recomputed from a derived percentage.
    discount_pct: Optional[float] = None
    tax_rate_id: Optional[int] = None

class InvoiceCreate(BaseModel):
    quotation_id: Optional[int]  = None
    project_id:   Optional[int]  = None
    client_id:    Optional[int]  = None
    amount:       float          = 0
    due_date:     Optional[str]  = None
    notes:        Optional[str]  = None
    items:        Optional[list[InvoiceItemCreate]] = None
    version:      Optional[int]  = None   # required on PUT for optimistic locking
    branch_id:    Optional[int]  = None   # branch == warehouse; resolved on create
    # The currency the deal was struck in. Omitted, the customer's own is used;
    # omitted with no customer preference, the company's. `exchange_rate` is a
    # negotiated rate — given, it is stored as given rather than replaced by
    # the table's figure.
    currency:      Optional[str]   = None
    exchange_rate: Optional[float] = None
    # A discount on the whole invoice: 'percent' (10 = 10% off) or 'amount'
    # (in the invoice's own currency). Taken off before VAT --- doc_discount.py.
    discount_type:  Optional[str]   = None
    discount_value: Optional[float] = None
    # Take the lines that name a stock item out of stock, as the till does.
    # None on an edit means "leave it as it is"; see invoice_stock.py.
    deduct_stock:   Optional[bool]  = None
    # The date the invoice was issued, YYYY-MM-DD. Omitted means today on a
    # create and "leave it as it is" on an edit --- see _invoice_date().
    invoice_date:   Optional[str]   = None

class PaymentCreate(BaseModel):
    amount:           float                   # value tendered, expressed in `currency`
    currency:         str   = "USD"           # 'USD' or 'LBP'
    exchange_rate:    Optional[float] = None  # LBP per USD — required when currency='LBP'
    method:           Optional[str] = "Cash"
    note:             Optional[str] = None
    cash_drawer_id:   Optional[int] = None    # which cash drawer received a cash payment
    # Which bank account a transfer, cheque or card settlement landed in. The
    # column has existed since bank accounts did; nothing ever filled it, so
    # every bank movement piled into one line and no balance could be
    # reconciled against a statement.
    bank_account_id:  Optional[int] = None
    idempotency_key:  str   # UUID required — generated by client via crypto.randomUUID()

class VoidRequest(BaseModel):
    reason: Optional[str] = "Voided"

# ── Helpers ───────────────────────────────────────────────────────────────
# Invoice numbers are derived from the row's own AUTOINCREMENT id, NOT from
# MAX(id)+1. The old MAX(id)+1 scheme read the current max and wrote a number
# in two non-atomic steps, so two concurrent creates could compute the SAME
# number and collide on the UNIQUE invoice_number constraint (one create then
# failed). Reserving the row first hands us an id that is unique by construction
# and never reused under AUTOINCREMENT, so the derived number is collision-free
# without any locking.
def _placeholder_invoice_number() -> str:
    """A guaranteed-unique temporary value to satisfy UNIQUE/NOT NULL for the
    instant between INSERT and the UPDATE that sets the real number."""
    return f"__pending__{uuid.uuid4().hex}"

def _invoice_prefix(db) -> str:
    from utils import get_setting
    # Empty or unset → default "INV-" (preserves prior behavior exactly).
    return get_setting(db, "invoice_prefix") or "INV-"

def _finalize_invoice_number(db, invoice_id: int, prefix: str,
                             source_type: str = None, source_reference: str = None) -> str:
    """Set the real, collision-free number on a freshly-inserted invoice row.
    Call right after the INSERT (before commit). Returns the number assigned.

    The sequence has always been the row id, so sales, POS, service and project
    invoices never collided — they only wore different prefixes. Origin now
    lives in `source_type` / `source_reference` instead, which is what lets one
    number series run across all of them while a POS sale stays identifiable.

    Six digits rather than four. Invoices already issued keep the number they
    were issued under: the number is stored, not derived at read time, so
    widening it changes nothing that has already been printed.
    """
    inv_no = f"{prefix}{datetime.utcnow().year}-{invoice_id:06d}"
    db.execute(
        "UPDATE invoices SET invoice_number=?, source_type=COALESCE(?, source_type), "
        " source_reference=COALESCE(?, source_reference) WHERE id=?",
        (inv_no, source_type, source_reference, invoice_id))
    return inv_no

def _apply_pending(row: dict) -> None:
    """An invoice awaiting approval is a draft: surface 'Pending Approval' as its
    display status and keep it off the overdue radar until it clears."""
    if row.get("approval_status") == "Pending Approval":
        row["payment_status"] = "Pending Approval"
        row["is_overdue"]     = False

def _enrich(row: dict, db) -> dict:
    total_paid = _payment_total(db, row["id"])
    amount     = float(row["amount"])
    row["total_paid"]     = money(total_paid)
    row["remaining"]      = money(amount - total_paid)
    row["payment_status"] = _derive_status(amount, total_paid, row.get("voided_at"))
    row["is_overdue"]     = _is_overdue(row.get("due_date"), row["payment_status"])
    _apply_pending(row)
    return row

def _table_exists(db, name):
    row = db.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row[0] > 0

def _ensure_invoice_items_table(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS invoice_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            name       TEXT    NOT NULL,
            quantity   REAL    NOT NULL DEFAULT 1,
            unit_price REAL    NOT NULL DEFAULT 0,
            discount   REAL    NOT NULL DEFAULT 0
        )
    """)
    db.commit()

def _has_payments(db, invoice_id: int) -> bool:
    row = db.execute(
        "SELECT COUNT(*) FROM invoice_payments WHERE invoice_id = ?", (invoice_id,)
    ).fetchone()
    return row[0] > 0

def _in_txn(item, fx_rate):
    """One base-priced line restated in the currency the customer is billed in.

    For prices that came off the company's own list rather than out of a
    negotiation — a service job's parts, a till sale — where the base figure is
    the original and the customer's is derived from it.
    """
    from types import SimpleNamespace
    fields = {k: getattr(item, k, None) for k in
              ("name", "quantity", "unit_price", "discount", "discount_pct",
               "tax_rate_id", "inventory_id", "revenue_account", "unit")}
    fields["unit_price"] = denomination.to_txn(fields.get("unit_price") or 0, fx_rate)
    if fields.get("discount"):
        fields["discount"] = denomination.to_txn(fields["discount"], fx_rate)
    return SimpleNamespace(**fields)


def _in_base(item, fx_rate):
    """One line restated in the base currency.

    A copy, never a mutation: `items` is what the customer agreed and is
    written to the document as such. Only unit price and any cash discount
    convert — quantities, tax rates and ids are currency-free.
    """
    from types import SimpleNamespace
    fields = {k: getattr(item, k, None) for k in
              ("name", "quantity", "unit_price", "discount", "discount_pct",
               "tax_rate_id", "inventory_id", "revenue_account", "unit")}
    fields["unit_price"] = denomination.to_base(fields.get("unit_price") or 0, fx_rate)
    if fields.get("discount"):
        fields["discount"] = denomination.to_base(fields["discount"], fx_rate)
    return SimpleNamespace(**fields)


def _price_items(db, items, fallback_amount, client_id=None,
                 doc_disc=None, out=None):
    """Roll up invoice line totals with per-line tax AND per-line discount.

    Per-line net is computed as `qty * unit_price - discount`, floored at 0.
    Tax is then computed on the discounted net (which matches how the rest of
    the world prices a discounted invoice — tax follows the customer's actual
    consideration, not the pre-discount sticker price). An itemless invoice
    treats `fallback_amount` as the net and applies the default rate.

    Returns (subtotal, tax_total, grand_total, line_tax) where line_tax is a
    list parallel to `items` of (tax_rate_id, tax_rate, tax_amount).

    `doc_disc` = (type, value) is a discount on the whole document, in the
    same currency as these prices. It is spread across the lines by net, each
    line is taxed on what is left, and `subtotal` is the net AFTER it. When
    `out` is a dict it receives the per-line shares (`allocs`) and the total
    taken off (`discount`). Without `doc_disc` nothing changes.
    """
    # The customer decides whether VAT applies at all: one registered as
    # exempt is charged none, whatever the line rates say.
    ctx = get_tax_context(db, client_id)
    line_tax = []
    allocs, d_total = [], 0.0
    if items:
        # Per-line net at cents (after the line's own discount). max(0,...)
        # keeps an over-large discount from producing a negative line that
        # would distort the rollup.
        nets = []
        for it in items:
            qty   = float(getattr(it, "quantity", 0) or 0)
            price = float(getattr(it, "unit_price", 0) or 0)
            disc  = float(getattr(it, "discount", 0) or 0)
            nets.append(money(max(0.0, qty * price - disc)))
        if doc_disc:
            d_total = doc_discount.total_for(sum(nets), *doc_disc)
        allocs = doc_discount.allocate(nets, d_total)
        subtotal = tax_total = 0.0
        for it, net, share in zip(items, nets, allocs):
            taxable = money(net - share)
            rid, rate, tax_amt = resolve_line_tax(ctx, it.tax_rate_id, taxable)
            subtotal  += taxable
            tax_total += tax_amt
            line_tax.append((rid, rate, tax_amt))
        # Header rollups are simple sums of cent-rounded lines, so they
        # always reconcile exactly with SUM(line.tax_amount).
        subtotal, tax_total = money(subtotal), money(tax_total)
    else:
        subtotal = money(fallback_amount or 0)
        if doc_disc:
            d_total = doc_discount.total_for(subtotal, *doc_disc)
            subtotal = money(subtotal - d_total)
        _, _, tax_total = resolve_line_tax(ctx, None, subtotal)
    if out is not None:
        out["allocs"], out["discount"] = allocs, money(d_total)
    return subtotal, tax_total, money(subtotal + tax_total), line_tax


# ── List ──────────────────────────────────────────────────────────────────
@router.get("/")
def list_invoices(
    status: Optional[str] = None,
    archived: ArchiveMode = "exclude",
    branch_id: Optional[int] = None,
    limit: Optional[int] = None,
    offset: int = 0,
    search: Optional[str] = None,
    client_id: Optional[int] = None,
    project_id: Optional[int] = None,
    # The issue date, inclusive at both ends (YYYY-MM-DD). What the export's
    # "last month" / "from-to" choice sends.
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    sort: Optional[str] = None,
    dir: str = "asc",
    user=Depends(require_perm("invoices", "view")),
    db: sqlite3.Connection = Depends(get_db),
):
    """List invoices.

    Backward-compatible pagination: with no `limit` the response is the full
    array exactly as before (the current UI and the finance aggregators rely on
    that). Pass `limit` (capped at 500) to get a `{items, total, limit, offset}`
    envelope instead — for scale-aware / programmatic consumers.
    """
    # `include_archived=1` returns archived invoices too (for the in-module
    # "Show archived" filter); the default view still hides them.
    conditions, params = [], []
    conditions.append(archive_clause(archived, "i.archived_at"))
    # Branch scoping: restricted users see only their branches; admins may pass
    # branch_id to focus one branch, or omit it to see all.
    bf, bp = branch_access.branch_filter(user, db, column="i.branch_id", selected=branch_id)
    if bf:
        conditions.append(bf[len(" AND "):])   # branch_filter returns a leading " AND "
        params += bp
    # Free-text search, server-side. The same five fields the list screen used
    # to match in the browser — which it could only do because it had already
    # downloaded every invoice. Doing it here is what lets that screen stop.
    if search and search.strip():
        like = f"%{search.strip()}%"
        conditions.append(
            "(i.invoice_number LIKE ? OR q.quote_number LIKE ? OR c.name LIKE ?"
            " OR p.name LIKE ? OR i.notes LIKE ?)"
        )
        params += [like] * 5
    if client_id is not None:
        conditions.append("i.client_id = ?")
        params.append(client_id)
    if project_id is not None:
        conditions.append("i.project_id = ?")
        params.append(project_id)
    if date_from:
        conditions.append("DATE(i.created_at) >= ?")
        params.append(date_from[:10])
    if date_to:
        conditions.append("DATE(i.created_at) <= ?")
        params.append(date_to[:10])
    where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    select_sql = f"""SELECT i.*,
                  p.name AS project_name,
                  c.name AS client_name, c.phone AS client_phone, c.email AS client_email,
                  q.quote_number,
                  COALESCE((SELECT SUM(ip.amount)
                            FROM invoice_payments ip
                            WHERE ip.invoice_id = i.id), 0) AS total_paid
           FROM invoices i
           LEFT JOIN projects   p ON i.project_id   = p.id
           LEFT JOIN clients    c ON i.client_id    = c.id
           LEFT JOIN quotations q ON i.quotation_id = q.id
           {where_clause}
           ORDER BY {{order_by}}"""

    # Sorting, from a fixed allow-list. `sort` reaches ORDER BY, which takes no
    # bind parameters, so nothing but a value from this map may ever be
    # interpolated. `payment_status` is absent on purpose: it is derived after
    # the query, so it is handled by the slower path below rather than faked
    # here.
    _SORTABLE = {
        "invoice_number": "i.invoice_number",
        "quote_number":   "q.quote_number",
        "client_name":    "c.name",
        "project_name":   "p.name",
        "amount":         "i.amount",
        "due_date":       "i.due_date",
        "created_at":     "i.created_at",
        "total_paid":     "total_paid",
        "remaining":      "(i.amount - total_paid)",
    }
    _direction = "DESC" if str(dir).lower() == "desc" else "ASC"
    # `id` breaks ties: created_at is to the second and many sort keys repeat,
    # and without a total order Postgres may return a tied row on two pages.
    order_by = (f"{_SORTABLE[sort]} {_direction}, i.id {_direction}"
                if sort in _SORTABLE else "i.created_at DESC, i.id DESC")
    select_sql = select_sql.format(order_by=order_by)
    # A derived sort key cannot be expressed in SQL, so it takes the same
    # fetch-derive-slice route as the derived `status` filter.
    _derived_sort = sort == "payment_status"

    def _derive(r):
        d          = dict(r)
        total_paid = float(d["total_paid"])
        d["total_paid"]     = round(total_paid, 4)
        d["remaining"]      = round(float(d["amount"]) - total_paid, 4)
        d["payment_status"] = _derive_status(float(d["amount"]), total_paid, d.get("voided_at"))
        d["is_overdue"]     = _is_overdue(d.get("due_date"), d["payment_status"])
        _apply_pending(d)
        return d

    # Fast path: no `status` filter and no derived sort key means the row set
    # and ordering are both plain SQL, so pagination pushes straight down to the
    # database (no full-table load).
    if limit is not None and not status and not _derived_sort:
        cap   = max(1, min(limit, 500))
        # Same JOINs as the row query: the search predicate reaches into
        # clients/projects/quotations, so a bare COUNT over `invoices` alone
        # would fail to resolve those columns.
        total = db.execute(
            f"""SELECT COUNT(*) FROM invoices i
                LEFT JOIN projects   p ON i.project_id   = p.id
                LEFT JOIN clients    c ON i.client_id    = c.id
                LEFT JOIN quotations q ON i.quotation_id = q.id
                {where_clause}""", params
        ).fetchone()[0]
        rows = db.execute(select_sql + " LIMIT ? OFFSET ?", params + [cap, offset]).fetchall()
        return {"items": [_derive(r) for r in rows], "total": total,
                "limit": cap, "offset": offset}

    # `status` (Overdue / Void / a payment state) is derived AFTER the query, so
    # it can't be a SQL predicate — fetch, derive, then filter. When paginating,
    # slice the filtered set so `total` is the true post-filter count.
    result = [_derive(r) for r in db.execute(select_sql, params).fetchall()]
    if status == "Overdue":
        result = [r for r in result if r["is_overdue"]]
    elif status == "Outstanding":
        # Everything still owing, which is Unpaid AND Partial together. It
        # exists because the dashboard's Outstanding card counts exactly this
        # set, and until now clicking it landed on an unfiltered list where the
        # 20 it promised could not be found — the card looked wrong when it was
        # the drill-down that was missing.
        #
        # An invoice awaiting approval is not in it: `_apply_pending` gives it
        # its own status, so it falls out here by construction rather than by a
        # second rule that could drift from the card's.
        result = [r for r in result if r["payment_status"] in ("Unpaid", "Partial")]
    elif status == "Void":
        result = [r for r in result if r["payment_status"] == "Void"]
    elif status:
        result = [r for r in result if r["payment_status"] == status and r["payment_status"] != "Void"]

    # Sort the derived value here, since SQL never saw it.
    if _derived_sort:
        result.sort(key=lambda r: (r.get("payment_status") or ""),
                    reverse=_direction == "DESC")

    if limit is not None:
        cap = max(1, min(limit, 500))
        return {"items": result[offset:offset + cap], "total": len(result),
                "limit": cap, "offset": offset}
    return result

# ── Single ────────────────────────────────────────────────────────────────
@router.get("/{invoice_id}")
def get_invoice(
    invoice_id: int,
    user=Depends(require_perm("invoices", "view")),
    db: sqlite3.Connection = Depends(get_db),
):
    row = db.execute(
        """SELECT i.*, p.name AS project_name,
                  c.name AS client_name, c.phone AS client_phone, c.email AS client_email,
                  c.allow_installments AS client_allow_installments,
                  c.default_installment_count AS client_installment_count,
                  c.default_installment_frequency AS client_installment_frequency,
                  c.preferred_currency AS client_preferred_currency,
                  q.quote_number
           FROM invoices i
           LEFT JOIN projects   p ON i.project_id   = p.id
           LEFT JOIN clients    c ON i.client_id    = c.id
           LEFT JOIN quotations q ON i.quotation_id = q.id
           WHERE i.id = ?""",
        (invoice_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, row["branch_id"])

    payments = db.execute(
        "SELECT * FROM invoice_payments WHERE invoice_id = ? ORDER BY paid_at DESC",
        (invoice_id,),
    ).fetchall()

    items = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY id",
        (invoice_id,),
    ).fetchall() if _table_exists(db, "invoice_items") else []

    d = _enrich(dict(row), db)
    d["payments"] = [dict(p) for p in payments]
    d["items"]    = line_items.attach_barcodes(db, [dict(i) for i in items])
    d["amounts_locked"] = _has_payments(db, invoice_id)
    # The plan, with each instalment's settled state derived from the payments
    # already counted above — never stored, so it cannot disagree with them.
    d["installments"] = installments.plan_for(db, invoice_id, d.get("total_paid") or 0)
    d["next_due"] = installments.next_due(d["installments"])
    return d

# ── Create ────────────────────────────────────────────────────────────────
def _invoice_date(value) -> Optional[str]:
    """A requested issue date as YYYY-MM-DD, or None when none was given.

    Refuses a date that is not a real calendar day, or one in the future. The
    server keeps UTC and the business does not, so "today" is the latest
    calendar day anywhere (UTC+14): an evening invoice in Beirut is dated the
    day the operator sees, never refused as tomorrow."""
    if value in (None, ""):
        return None
    text = str(value).strip()[:10]
    try:
        day = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "The invoice date must be a date (YYYY-MM-DD).")
    if day.date() > (datetime.utcnow() + timedelta(hours=14)).date():
        raise HTTPException(400, "The invoice date cannot be in the future.")
    if day.year < 2000:
        raise HTTPException(400, "The invoice date is not valid.")
    return text


def _check_redate(db, inv, new_date: str) -> None:
    """Everything that must hold before an invoice's date moves. Raises 400.

    The old date's period was already checked by the caller; the new one and
    the dates of the entries that will be reversed are checked here."""
    invoice_id = inv["id"]
    if db.execute("SELECT 1 FROM pos_sales WHERE invoice_id=?", (invoice_id,)).fetchone():
        raise HTTPException(400, "A till sale keeps the date it was rung up on; "
                                 "its date cannot be changed.")
    _check_period_locked(db, new_date)
    for src in ("invoice", invoice_stock.SOURCE):
        je = accounting.source_entry(db, src, invoice_id)
        if je:
            _check_period_locked(db, str(je["entry_date"])[:10])
    # Money cannot arrive for an invoice before it exists, nor goods come back.
    first_paid = db.execute(
        "SELECT MIN(paid_at) AS d FROM invoice_payments WHERE invoice_id=?",
        (invoice_id,)).fetchone()
    if first_paid and first_paid["d"] and new_date > str(first_paid["d"])[:10]:
        raise HTTPException(
            400, f"A payment on this invoice was received on {str(first_paid['d'])[:10]}; "
                 "the invoice date cannot be later than that.")
    first_return = db.execute(
        "SELECT MIN(return_date) AS d FROM sales_returns "
        "WHERE invoice_id=? AND voided_at IS NULL",
        (invoice_id,)).fetchone()
    if first_return and first_return["d"] and new_date > str(first_return["d"])[:10]:
        raise HTTPException(
            400, f"A credit note on this invoice is dated {str(first_return['d'])[:10]}; "
                 "the invoice date cannot be later than that.")


def _redate_invoice(db, user, inv, new_date: str) -> None:
    """Move the invoice and its ledger entries to `new_date`. Does not commit.

    The receivable and the cost of goods move with it (reversed on their own
    date, posted again on the new one). The exchange rate written on the
    invoice is kept: it is the rate the deal was struck at, and changing it
    would change what the customer owes. Stock movements keep the time the
    goods really left."""
    old = str(inv["created_at"])
    db.execute("UPDATE invoices SET created_at=? WHERE id=?",
               (new_date + old[10:], inv["id"]))
    reason = f"Invoice {inv['invoice_number']} date changed"
    for src in ("invoice", invoice_stock.SOURCE):
        accounting.redate_source(db, src, inv["id"], new_date,
                                 reason=reason, created_by=user["id"])


def build_invoice(
    db, *, user,
    client_id=None,
    items=None,
    amount=None,
    due_date=None,
    notes=None,
    quotation_id=None,
    project_id=None,
    service_job_id=None,
    branch_id=None,
    apply_promos=True,
    gate_approval=True,
    currency=None,
    exchange_rate=None,
    prices_in_base=False,
    discount_type=None,
    discount_value=None,
    invoice_date=None,
):
    """Create one invoice and its item rows. The single correct way to raise an
    invoice from anywhere in the system.

    Does NOT commit and does NOT write the audit log: the caller owns the
    transaction and logs under its own module label, so a service job or a
    quotation records the event as its own rather than as an invoice edit.

    This exists because it was previously impossible to reuse. `create_invoice`
    was the only correct constructor and it is a FastAPI endpoint, so
    `quotations.convert_to_invoice` re-implemented it by hand and drifted: it
    lost the approval gate, the branch tag, and the discount, inventory and
    promotion columns on its items. A third copy would have compounded that.

    `items` is duck-typed - anything with .name/.quantity/.unit_price and
    optionally .discount/.discount_pct/.tax_rate_id/.inventory_id/
    .revenue_account. `_price_items` already reads them with getattr, so a
    SimpleNamespace works as well as a Pydantic model.

    `apply_promos=False` is for callers whose lines already carry a negotiated
    discount (a quotation): re-running promotions there would either
    double-discount or overwrite the figure the customer was quoted.

    Returns {invoice_id, invoice_number, subtotal, tax_total, amount,
             pending_approval}.
    """
    _ensure_invoice_items_table(db)
    # Validate foreign relations up front: a stale id must return a clean 400,
    # never an unhandled FOREIGN KEY IntegrityError (HTTP 500).
    if client_id is not None and not db.execute(
        "SELECT 1 FROM clients WHERE id=?", (client_id,)).fetchone():
        raise HTTPException(400, "Client not found")
    if project_id is not None and not db.execute(
        "SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
        raise HTTPException(400, "Project not found")
    if quotation_id is not None and not db.execute(
        "SELECT 1 FROM quotations WHERE id=?", (quotation_id,)).fetchone():
        raise HTTPException(400, "Quotation not found")
    if service_job_id is not None and not db.execute(
        "SELECT 1 FROM service_jobs WHERE id=?", (service_job_id,)).fetchone():
        raise HTTPException(400, "Service job not found")

    # An invoice may be raised with an earlier date (the paper one was written
    # last week). Everything dated by the invoice follows it: the rate, the
    # default due date, the receivable and the cost of goods.
    issued = _invoice_date(invoice_date)
    if issued:
        _check_period_locked(db, issued)

    items = items or []
    # Promotions fill an empty line discount BEFORE pricing, so tax lands on the
    # discounted net exactly as it does for a hand-entered discount. The
    # quantity cap is deliberately NOT consumed here - an invoice can be
    # drafted, edited and voided, so metering it would burn units of a promotion
    # the customer may never receive. POS stays the metered channel.
    promo_ids = apply_promotions_to_lines(db, items) if apply_promos else []

    # The prices on the lines are in the currency the deal was struck in —
    # that is what the operator typed and what the customer agreed. Where no
    # currency is given, the customer's own is used, falling back to the
    # company's; either way an all-base invoice behaves exactly as before.
    client_name = None
    if currency is None and client_id is not None:
        row = db.execute("SELECT name, preferred_currency FROM clients WHERE id=?",
                         (client_id,)).fetchone()
        if row:
            currency, client_name = row["preferred_currency"], row["name"]
    try:
        txn_currency, fx_rate = denomination.resolve(
            db, currency, on_date=issued or _today(), rate=exchange_rate)
    except denomination.RateUnavailable as e:
        # Name the customer. Without it this reads as a system fault rather
        # than "this customer is set to a currency you have no rate for", and
        # the operator has no idea which of the two things to go and fix.
        detail = str(e)
        if client_name:
            detail = (f"{client_name} is set to be invoiced in {currency}. "
                      + detail)
        raise HTTPException(400, detail)

    # Priced twice, deliberately. Converting the totals afterwards leaves the
    # base lines not summing to the base total, and the revenue split reads the
    # lines. Pricing each side from its own prices keeps both internally
    # consistent, and for a base-currency invoice the second pass is the first.
    #
    # `prices_in_base` says which side the caller's prices are on. An operator
    # typing a negotiated figure is quoting the customer's currency. A service
    # job or a till sale is not: its prices came off the company's own price
    # list, in the company's own currency, and billing a European customer
    # means converting that list at the day's rate — which is what any business
    # with a dollar price list does.
    # A discount on the whole invoice, applied to each side in that side's
    # own money: a percentage is the same on both; a fixed amount is typed in
    # the currency the prices were given in and converted for the other.
    d_type, d_value = doc_discount.normalise(discount_type, discount_value)
    base_disc = txn_disc = (d_type, d_value) if d_type else None
    if d_type == "amount" and not denomination.is_base(txn_currency):
        if prices_in_base:
            txn_disc = (d_type, denomination.to_txn(d_value, fx_rate))
        else:
            base_disc = (d_type, denomination.to_base(d_value, fx_rate))
    base_out, txn_out = {}, {}

    if prices_in_base or denomination.is_base(txn_currency):
        base_items = items
        subtotal, tax_total, computed_amount, line_tax = _price_items(
            db, items, amount, client_id, base_disc, base_out)
        if denomination.is_base(txn_currency):
            txn_subtotal, txn_tax_total, txn_amount, txn_line_tax = (
                subtotal, tax_total, computed_amount, line_tax)
            txn_out = base_out
        else:
            txn_items = [_in_txn(it, fx_rate) for it in items]
            txn_subtotal, txn_tax_total, txn_amount, txn_line_tax = _price_items(
                db, txn_items, denomination.to_txn(amount, fx_rate) if amount else amount,
                client_id, txn_disc, txn_out)
            items = txn_items      # the line rows print the customer's price
    else:
        txn_subtotal, txn_tax_total, txn_amount, txn_line_tax = _price_items(
            db, items, amount, client_id, txn_disc, txn_out)
        base_items = [_in_base(it, fx_rate) for it in items]
        subtotal, tax_total, computed_amount, line_tax = _price_items(
            db, base_items, denomination.to_base(amount, fx_rate) if amount else amount,
            client_id, base_disc, base_out)
    base_allocs = base_out.get("allocs") or [0.0] * len(base_items)
    if txn_amount <= 0:
        raise HTTPException(400, "Invoice amount must be positive")
    if computed_amount <= 0:
        raise HTTPException(400, "Invoice amount must be positive")

    now = _now()
    if issued and issued != now[:10]:
        now = issued + now[10:]          # the chosen day, at the time it was keyed in
    if not due_date:
        terms_row = db.execute(
            "SELECT value FROM settings WHERE key='payment_terms_days'").fetchone()
        days = int(terms_row["value"]) if terms_row else 15
        due_date = (datetime.strptime(now[:10], "%Y-%m-%d")
                    + timedelta(days=days)).strftime("%Y-%m-%d")

    # Reserve the row first (placeholder number), then derive the real number
    # from its id - see the helper notes; this is what makes concurrent creates
    # collision-free.
    branch_id = branch_access.resolve_branch_id(user, db, branch_id)
    cur = db.execute(
        "INSERT INTO invoices "
        "(invoice_number, quotation_id, project_id, service_job_id, client_id, amount, "
        " subtotal, tax_total, due_date, notes, created_at, version, branch_id, "
        " currency, exchange_rate, txn_amount, txn_subtotal, txn_tax_total) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)",
        (_placeholder_invoice_number(), quotation_id, project_id, service_job_id,
         client_id, computed_amount, subtotal, tax_total, due_date, notes, now,
         branch_id,
         # The rate is written down here and never looked up again: a rate
         # entered next month must not restate an invoice issued today.
         txn_currency, fx_rate, txn_amount, txn_subtotal, txn_tax_total),
    )
    invoice_id = cur.lastrowid
    if d_type:
        db.execute(
            "UPDATE invoices SET discount_type=?, discount_value=?, "
            "       discount_total=?, txn_discount_total=? WHERE id=?",
            (d_type, d_value, base_out.get("discount", 0.0),
             txn_out.get("discount", 0.0), invoice_id))
    # Which of them raised this. Derived from the link the caller already
    # passed rather than a new argument every call site would have to remember.
    if service_job_id:
        _src = "service"
        _ref = (db.execute("SELECT job_number FROM service_jobs WHERE id=?",
                           (service_job_id,)).fetchone() or {})
        _ref = _ref["job_number"] if _ref else None
    elif quotation_id:
        _src = "quotation"
        _ref = (db.execute("SELECT quote_number FROM quotations WHERE id=?",
                           (quotation_id,)).fetchone() or {})
        _ref = _ref["quote_number"] if _ref else None
    elif project_id:
        _src, _ref = "project", None
    else:
        _src, _ref = "sales", None
    inv_no     = _finalize_invoice_number(db, invoice_id, _invoice_prefix(db), _src, _ref)
    for idx, item in enumerate(items):
        rid, rate, tax_amt = line_tax[idx]
        base_item = base_items[idx]
        _, _, txn_tax_amt = txn_line_tax[idx]
        db.execute(
            "INSERT INTO invoice_items "
            "(invoice_id, name, quantity, unit_price, discount, discount_pct, "
            " tax_rate_id, tax_rate, tax_amount, inventory_id, promotion_id, "
            " revenue_account, txn_unit_price, txn_tax_amount, doc_discount, unit) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (invoice_id, item.name, item.quantity, base_item.unit_price,
             float(getattr(base_item, "discount", 0) or 0),
             getattr(item, "discount_pct", None),
             rid, rate, tax_amt,
             getattr(item, "inventory_id", None),
             promo_ids[idx] if idx < len(promo_ids) else None,
             # NULL means 4000 Sales Revenue. Only a service labour charge sets
             # this, so every other caller keeps today's behaviour exactly.
             getattr(item, "revenue_account", None),
             item.unit_price, txn_tax_amt,
             # This line's share of a discount on the whole invoice (base).
             base_allocs[idx] if idx < len(base_allocs) else 0.0,
             line_items.unit_for(db, item)),
        )

    # An active policy can gate the invoice behind approval. A gated invoice is
    # parked in 'Pending Approval' (it takes no payments and its project advance
    # is deferred to approval - see approval_engine.apply_resolution).
    needs_approval = False
    if gate_approval:
        entity_data = {
            "amount":    float(computed_amount or 0),
            "subtotal":  float(subtotal or 0),
            "tax_total": float(tax_total or 0),
        }
        needs_approval = evaluate_and_apply(
            db, module="invoice", action="create",
            entity_data=entity_data, user_id=user["id"],
            entity_id=invoice_id, entity_label=inv_no,
        )
    if needs_approval:
        db.execute("UPDATE invoices SET approval_status='Pending Approval' WHERE id=?",
                   (invoice_id,))
    else:
        # Auto-advance the linked project's status to Invoiced (forward-only).
        bump_project_status(db, project_id, "Invoiced")
        # Book the claim on the customer. Deferred until approval for a gated
        # invoice: one parked in 'Pending Approval' takes no payments and may
        # yet be rejected (which voids it), so it is not yet a receivable.
        # approval_engine posts it on approval instead.
        accounting.post_receivable(
            db, invoice_id,
            invoice_number=inv_no, amount=computed_amount,
            entry_date=now[:10], created_by=user["id"], branch_id=branch_id,
        )

    return {
        "invoice_id": invoice_id, "invoice_number": inv_no,
        "subtotal": subtotal, "tax_total": tax_total, "amount": computed_amount,
        "pending_approval": bool(needs_approval),
    }


@router.post("/")
def create_invoice(
    data: InvoiceCreate,
    user=Depends(require_perm("invoices", "create")),
    db: sqlite3.Connection = Depends(get_db),
):
    res = build_invoice(
        db, user=user,
        client_id=data.client_id, items=data.items, amount=data.amount,
        due_date=data.due_date, notes=data.notes,
        quotation_id=data.quotation_id, project_id=data.project_id,
        branch_id=data.branch_id,
        currency=data.currency, exchange_rate=data.exchange_rate,
        discount_type=data.discount_type, discount_value=data.discount_value,
        invoice_date=data.invoice_date,
    )
    # All or nothing: an invoice asked to take its goods and short of them is
    # not created at all, rather than created without the stock it promised.
    stock = None
    if data.deduct_stock and not res["pending_approval"]:
        try:
            stock = invoice_stock.deduct(db, user, res["invoice_id"],
                                         entry_date=_invoice_date(data.invoice_date))
        except invoice_stock.StockError as e:
            db.rollback()
            raise HTTPException(400, str(e))
    log_action(db, user, "create", "invoice", res["invoice_id"],
               res["invoice_number"], {"amount": res["amount"],
                                       **({"stock_cost": stock["cost"]} if stock else {})})
    db.commit()
    return {
        "id": res["invoice_id"], "invoice_number": res["invoice_number"],
        "pending_approval": res["pending_approval"],
        "stock": stock,
        "message": ("Invoice pending approval" if res["pending_approval"]
                    else "Invoice created"),
    }

# ── Update ────────────────────────────────────────────────────────────────
@router.put("/{invoice_id}")
def update_invoice(
    invoice_id: int,
    data: InvoiceCreate,
    user=Depends(require_perm("invoices", "edit")),
    db: sqlite3.Connection = Depends(get_db),
):
    _ensure_invoice_items_table(db)
    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if inv["voided_at"]:
        raise HTTPException(400, "Voided invoices cannot be edited.")
    # A finalised (locked-month / closed-year) invoice can't be edited.
    _check_period_locked(db, inv["created_at"])

    # ── Optimistic locking ────────────────────────────────────────────────
    if data.version is not None and data.version != inv["version"]:
        raise HTTPException(
            409,
            "This invoice was modified by another user. Please refresh and try again."
        )

    # A new issue date is checked before anything is written; it is applied
    # last, so it moves whatever entries the rest of the edit leaves live.
    old_date = str(inv["created_at"])[:10]
    new_date = _invoice_date(data.invoice_date)
    if new_date == old_date:
        new_date = None
    if new_date:
        _check_redate(db, inv, new_date)

    has_payments = _has_payments(db, invoice_id)
    stock_was = invoice_stock.is_deducted(inv)
    stock_want = stock_was if data.deduct_stock is None else bool(data.deduct_stock)
    if stock_was and not stock_want and returns.live_sales_returns(db, invoice_id):
        raise HTTPException(409, "A credit note has returned goods from this invoice. "
                                 "Void it before putting the rest back in stock.")

    # A credit note names this invoice's lines and its customer. Changing
    # either underneath it would leave the note returning goods that are no
    # longer on the invoice, or credit held for somebody else.
    if returns.live_sales_returns(db, invoice_id):
        if data.client_id != inv["client_id"]:
            raise HTTPException(409, "This invoice has a credit note; its customer "
                                     "cannot be changed. Void the credit note first.")
        has_payments = True

    if has_payments:
        # Amounts are LOCKED once payments exist — only metadata may change.
        # The row count comes from the cursor: `SELECT changes()` is a SQLite
        # function, and on PostgreSQL it made every edit of a part-paid
        # invoice (a new due date, say) a 500.
        rows_updated = db.execute(
            "UPDATE invoices "
            "SET quotation_id=?, project_id=?, client_id=?, due_date=?, notes=?, "
            "    version=version+1 "
            "WHERE id=? AND version=?",
            (data.quotation_id, data.project_id, data.client_id,
             data.due_date, data.notes,
             invoice_id, inv["version"]),
        ).rowcount
        if rows_updated == 0:
            raise HTTPException(409, "This invoice was modified by another user. Please refresh and try again.")
        # The lines cannot change here, so the stock only moves if the switch did.
        try:
            if stock_was and not stock_want:
                invoice_stock.restore(db, user, invoice_id, note="Taken off the invoice")
            elif stock_want and not stock_was:
                invoice_stock.deduct(db, user, invoice_id)
        except invoice_stock.StockError as e:
            db.rollback()
            raise HTTPException(400, str(e))
        log_action(db, user, "update", "invoice", invoice_id,
                   inv["invoice_number"], {"note": "metadata only — amounts locked"})
    else:
        items    = data.items or []
        promo_ids = apply_promotions_to_lines(db, items)
        d_type, d_value = doc_discount.normalise(data.discount_type, data.discount_value)
        d_out = {}
        subtotal, tax_total, computed_amount, line_tax = _price_items(
            db, items, data.amount, data.client_id,
            (d_type, d_value) if d_type else None, d_out)
        d_allocs = d_out.get("allocs") or [0.0] * len(items)

        rows_updated = db.execute(
            "UPDATE invoices "
            "SET quotation_id=?, project_id=?, client_id=?, amount=?, subtotal=?, tax_total=?, "
            "    due_date=?, notes=?, version=version+1 "
            "WHERE id=? AND version=?",
            (data.quotation_id, data.project_id, data.client_id,
             computed_amount, subtotal, tax_total, data.due_date, data.notes,
             invoice_id, inv["version"]),
        ).rowcount
        if rows_updated == 0:
            raise HTTPException(409, "This invoice was modified by another user. Please refresh and try again.")
        db.execute(
            "UPDATE invoices SET discount_type=?, discount_value=?, discount_total=?, "
            "       txn_discount_total=? WHERE id=?",
            (d_type, d_value if d_type else None, d_out.get("discount", 0.0),
             d_out.get("discount", 0.0), invoice_id))

        # Restate the receivable to the new total. Only reachable when the
        # invoice has NO payments (amounts are locked once money arrives), so
        # the old claim can be reversed outright rather than adjusted. Without
        # this, editing a $2,000 invoice down to $500 would leave a $2,000
        # asset on the balance sheet for ever.
        if money(computed_amount or 0) != money(inv["amount"] or 0):
            accounting.reverse_source(
                db, "invoice", invoice_id,
                memo=f"Restated — invoice {inv['invoice_number']} amended",
                created_by=user["id"])
            accounting.post_receivable(
                db, invoice_id,
                invoice_number=inv["invoice_number"], amount=computed_amount,
                entry_date=_now()[:10], created_by=user["id"],
                branch_id=inv["branch_id"])

        # The goods the old lines took go back first, at the cost they left
        # at; the new lines take theirs below. Anything else would leave stock
        # moved for lines that no longer exist.
        if stock_was:
            invoice_stock.restore(db, user, invoice_id, note="Invoice edited")
        db.execute("DELETE FROM invoice_items WHERE invoice_id=?", (invoice_id,))
        for idx, item in enumerate(items):
            rid, rate, tax_amt = line_tax[idx]
            # `discount` must be written here too. It was omitted, so editing an
            # invoice silently reset every per-line discount to 0 while the
            # stored total kept the discounted figure — a document that no
            # longer added up, and a customer quietly losing the discount they
            # were given.
            db.execute(
                "INSERT INTO invoice_items "
                "(invoice_id, name, quantity, unit_price, discount, discount_pct, tax_rate_id, "
                " tax_rate, tax_amount, inventory_id, promotion_id, doc_discount, unit) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (invoice_id, item.name, item.quantity, item.unit_price,
                 float(getattr(item, "discount", 0) or 0),
                 getattr(item, "discount_pct", None),
                 rid, rate, tax_amt,
                 getattr(item, "inventory_id", None),
                 promo_ids[idx] if idx < len(promo_ids) else None,
                 d_allocs[idx] if idx < len(d_allocs) else 0.0,
                 line_items.unit_for(db, item)),
            )
        if stock_want:
            try:
                invoice_stock.deduct(db, user, invoice_id)
            except invoice_stock.StockError as e:
                db.rollback()
                raise HTTPException(400, str(e))
        log_action(db, user, "update", "invoice", invoice_id,
                   inv["invoice_number"], {"amount": computed_amount})

    if new_date:
        try:
            _redate_invoice(db, user, inv, new_date)
        except ValueError as e:
            db.rollback()
            raise HTTPException(400, f"The invoice date could not be changed: {e}")
        log_action(db, user, "update", "invoice", invoice_id, inv["invoice_number"],
                   {"invoice_date": {"from": old_date, "to": new_date}})

    db.commit()
    return {"message": "Invoice updated"}

# ── Void (replaces delete for invoices with payments) ─────────────────────
@router.patch("/{invoice_id}/void")
def void_invoice(
    invoice_id: int,
    data: VoidRequest,
    user=Depends(require_perm("invoices", "delete")),
    db: sqlite3.Connection = Depends(get_db),
):
    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if inv["voided_at"]:
        raise HTTPException(400, "Invoice is already voided.")
    # A credit note already took part of this sale back. Voiding the rest
    # underneath it would reverse those lines twice.
    if returns.live_sales_returns(db, invoice_id):
        raise HTTPException(409, "This invoice has a credit note against it. Void "
                                 "the credit note first, then the invoice.")
    if db.execute("SELECT 1 FROM invoice_payments WHERE invoice_id=? AND method=?",
                  (invoice_id, returns.CUSTOMER_CREDIT)).fetchone():
        raise HTTPException(409, "Part of this invoice was paid from customer credit. "
                                 "Remove that payment first so the credit goes back.")
    # Can't void an invoice that belongs to a locked month / closed year —
    # reopen the period (or post a credit note in an open one) instead.
    _check_period_locked(db, inv["created_at"])
    now = _now()
    db.execute(
        "UPDATE invoices SET voided_at=?, void_reason=?, version=version+1 WHERE id=?",
        (now, data.reason or "Voided", invoice_id),
    )
    # NOTE: no projects.actual_cost adjustment here. Invoices are project
    # REVENUE — only expenses feed actual_cost (see routers/finance.py), and
    # invoice creation never increments it, so there is nothing to walk back.
    # Reverse the ledger entry for every payment on the voided invoice so the
    # books no longer recognise the revenue.
    for pay in db.execute(
        "SELECT id FROM invoice_payments WHERE invoice_id=?", (invoice_id,)
    ).fetchall():
        accounting.reverse_source(db, "invoice_payment", pay["id"],
                                  memo=f"Reversal — voided invoice {inv['invoice_number']}",
                                  created_by=user["id"])
    # And the receivable itself. Reversing only the payments would leave the
    # full claim and its deferred revenue standing on a voided invoice, so the
    # balance sheet would keep asserting an asset the business no longer has.
    accounting.reverse_source(db, "invoice", invoice_id,
                              memo=f"Reversal — voided invoice {inv['invoice_number']}",
                              created_by=user["id"])
    # And whatever left the shelf under it. Reversing only the money left the
    # goods gone and their cost sitting in COGS against no revenue — a loss the
    # size of stock the business still owned, in books that balanced and so
    # never complained. A no-op for an ordinary invoice, which moves nothing.
    undone = sale_reversal.reverse_fulfilment(
        db, inv, note=f"Voided invoice {inv['invoice_number']}",
        user_id=user["id"], now=now)
    # ...including goods the invoice itself took out of stock.
    undone["stock_restored"] = invoice_stock.restore(
        db, user, invoice_id, note=f"Voided invoice {inv['invoice_number']}")
    log_action(db, user, "void", "invoice", invoice_id,
               inv["invoice_number"],
               {"reason": data.reason or "Voided", **undone})
    db.commit()
    return {"message": "Invoice voided", "voided_at": now, **undone}


@router.patch("/{invoice_id}/unvoid")
def unvoid_invoice(
    invoice_id: int,
    user=Depends(require_perm("invoices", "delete")),
    db: sqlite3.Connection = Depends(get_db),
):
    """Reverse a void: the invoice returns to all financial totals and the
    ledger entry for every payment is re-posted (void had reversed them).

    POS-sale invoices are excluded — a POS return already restocked the
    goods and is final; unvoiding here would desync stock and COGS."""
    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if not inv["voided_at"]:
        raise HTTPException(400, "Invoice is not voided.")
    # An invoice that moved goods cannot be unvoided. Voiding it put the stock
    # back and reversed the cost with it; bringing the invoice back would
    # restore the revenue and the receivable while the goods stayed on the
    # shelf — income against stock the business still has. Raise it again
    # instead, which takes the goods back out the same way the first one did.
    if db.execute("SELECT 1 FROM pos_sales WHERE invoice_id=?", (invoice_id,)).fetchone():
        raise HTTPException(
            400, "POS-sale invoices cannot be unvoided — the void already "
                 "restocked the goods. Ring the sale up again instead.")
    # A service job that has since been REOPENED has already had its parts put
    # back and their cost reversed. Restoring the invoice would bill the
    # customer for parts sitting in the warehouse. A job still marked Done kept
    # its parts and its cost, so unvoiding it is sound.
    job_id = _col(inv, "service_job_id")
    if job_id:
        job = db.execute("SELECT status FROM service_jobs WHERE id=?",
                         (job_id,)).fetchone()
        if job and job["status"] != "Done":
            raise HTTPException(
                400, "This job was reopened after the invoice was voided, and its "
                     "parts went back to stock. Complete the job again to bill it.")
    # Same period rules as void: the invoice's month and today's (where the
    # re-recognition entries land) must both be open.
    _check_period_locked(db, inv["created_at"])
    _check_period_locked(db, _now())

    db.execute(
        "UPDATE invoices SET voided_at=NULL, void_reason=NULL, version=version+1 WHERE id=?",
        (invoice_id,),
    )
    # Re-recognise every payment in the ledger. The void reversed the live
    # entry per payment, so post_entry's idempotency guard sees no live entry
    # and a fresh posting goes through — the GL history keeps all three
    # movements (original, reversal, re-recognition) for the audit trail.
    today = _now()[:10]
    # The receivable first: payment_lines below asks whether a live one exists,
    # so re-posting the payments before it would give them the legacy shape and
    # leave the restored claim standing unrelieved for ever.
    accounting.post_receivable(
        db, invoice_id,
        invoice_number=inv["invoice_number"], amount=float(inv["amount"] or 0),
        entry_date=today, created_by=user["id"], branch_id=inv["branch_id"],
    )
    for pay in db.execute(
        "SELECT * FROM invoice_payments WHERE invoice_id=?", (invoice_id,)
    ).fetchall():
        accounting.post_entry(
            db,
            entry_date=today,
            memo=f"Unvoid — payment re-recognised — {inv['invoice_number']}",
            # Split the same way the original payment was, or a void followed
            # by an unvoid would quietly move service revenue into the goods
            # account.
            lines=accounting.payment_lines(
                db, invoice_id,
                # Re-posted where the original went, bank account and
                # all, or an unvoid quietly moves money between accounts.
                cash_code=accounting.money_account_for(
                    db, method=pay["method"], currency=pay["paid_currency"],
                    bank_account_id=_col(pay, "bank_account_id")),
                amount=float(pay["amount"]),
                method_memo=f"{pay['method']} ({pay['paid_currency'] or 'USD'})",
            ),
            source_type="invoice_payment", source_id=pay["id"], created_by=user["id"],
            branch_id=inv["branch_id"],
        )
    log_action(db, user, "unvoid", "invoice", invoice_id, inv["invoice_number"])
    db.commit()
    return {"message": "Invoice restored"}


# ── Take the goods out of stock / put them back ───────────────────────────
def _stock_target(db, user, invoice_id):
    inv = db.execute("SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL",
                     (invoice_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    _check_period_locked(db, _now()[:7] + "-01")
    return inv


@router.post("/{invoice_id}/stock")
def take_out_of_stock(invoice_id: int, user=Depends(require_perm("invoices", "edit")),
                      db: sqlite3.Connection = Depends(get_db)):
    """Take this invoice's stock lines off the shelf, at cost --- see invoice_stock."""
    inv = _stock_target(db, user, invoice_id)
    try:
        out = invoice_stock.deduct(db, user, invoice_id)
    except invoice_stock.StockError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    log_action(db, user, "stock_out", "invoice", invoice_id, inv["invoice_number"], out)
    db.commit()
    return {"message": "Taken out of stock", **out}


@router.delete("/{invoice_id}/stock")
def put_back_in_stock(invoice_id: int, user=Depends(require_perm("invoices", "edit")),
                      db: sqlite3.Connection = Depends(get_db)):
    """Undo it: the goods back at the cost they left at, the cost unposted."""
    inv = _stock_target(db, user, invoice_id)
    if not invoice_stock.is_deducted(inv):
        raise HTTPException(400, "This invoice has not taken anything out of stock.")
    if inv["voided_at"]:
        raise HTTPException(400, "This invoice is voided; its goods are already back.")
    if returns.live_sales_returns(db, invoice_id):
        raise HTTPException(409, "A credit note has returned goods from this invoice. "
                                 "Void it before putting the rest back in stock.")
    units = invoice_stock.restore(db, user, invoice_id, note="Put back from invoice")
    log_action(db, user, "stock_back", "invoice", invoice_id, inv["invoice_number"],
               {"units": units})
    db.commit()
    return {"message": "Put back in stock", "units": units}


# ── Add payment ───────────────────────────────────────────────────────────
@router.post("/{invoice_id}/payments")
def add_payment(
    invoice_id: int,
    data: PaymentCreate,
    user=Depends(require_perm("invoices", "create")),
    db: sqlite3.Connection = Depends(get_db),
):
    if data.amount <= 0:
        raise HTTPException(400, "Payment amount must be positive")
    # Milder here than at the till — the amount is what the operator typed, so
    # an unknown method cannot invent money — but it still decides which
    # account the money lands in, and an unrecognised one silently lands it in
    # cash. A transfer recorded under a word nobody recognises overstates the
    # till and leaves the bank short by the same amount.
    from_credit = (data.method or "").strip().lower() == returns.CUSTOMER_CREDIT.lower()
    if from_credit:
        # Paid from what a credit note left the customer --- no money moves,
        # the liability we held for them settles their claim instead.
        data.method = returns.CUSTOMER_CREDIT
        if (data.currency or currency_mod.FUNCTIONAL).upper() != currency_mod.FUNCTIONAL:
            raise HTTPException(400, "Customer credit is held in "
                                     f"{currency_mod.FUNCTIONAL}.")
    elif (data.method or "").strip().lower() == returns.CREDIT_NOTE.lower():
        raise HTTPException(400, "A credit note is applied by raising a return, "
                                 "not entered as a payment.")
    elif not accounting.is_payment_method(data.method):
        raise HTTPException(
            400, f"'{data.method}' is not a payment method. Use one of: "
                 + ", ".join(accounting.PAYMENT_METHODS) + ".")

    # ── Resolve the currency the client paid in ───────────────────────────
    # `amount` is what the client tendered, in `currency`. The invoice balance
    # is always tracked in USD, so an LBP payment is converted at the rate the
    # user supplies; `usd_amount` is what reduces the balance.
    currency = (data.currency or currency_mod.FUNCTIONAL).upper()
    if currency not in currency_mod.SUPPORTED:
        raise HTTPException(
            400, f"Unsupported payment currency '{currency}'. This system "
                 "handles " + ", ".join(currency_mod.SUPPORTED) + ".")
    if currency == currency_mod.FUNCTIONAL:
        rate        = None
        usd_amount  = money(data.amount)
        paid_amount = data.amount
    else:
        # Any currency that is not the functional one needs a rate. The caller's
        # takes precedence and is stored on the payment, so an accountant can
        # override when a contract dictates a different one; otherwise the rate
        # in force for THAT currency is used.
        #
        # It used to read the newest row of any currency, which was correct
        # while pounds were the only foreign currency and silently wrong the
        # moment a second one existed — a euro rate would have been applied to
        # a pound payment.
        if data.exchange_rate and data.exchange_rate > 0:
            rate = float(data.exchange_rate)
        else:
            rate = currency_mod.rate_on(db, currency)
        if not rate or rate <= 0:
            raise HTTPException(
                400,
                f"An exchange rate is required for {currency} payments. No "
                f"{currency} rate is configured — set one in Settings → "
                "Exchange Rate first.")
        usd_amount  = money(data.amount / rate)
        paid_amount = data.amount
    if usd_amount <= 0:
        raise HTTPException(400, "Payment amount must be positive")

    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if inv["voided_at"]:
        raise HTTPException(400, "Cannot add payments to a voided invoice.")
    if inv["approval_status"] == "Pending Approval":
        raise HTTPException(400, "Cannot record payments on an invoice awaiting approval.")

    _check_period_locked(db, _now()[:7] + "-01")

    # ── Idempotency check ─────────────────────────────────────────────────
    if data.idempotency_key:
        existing = db.execute(
            "SELECT id FROM invoice_payments WHERE idempotency_key = ?",
            (data.idempotency_key,),
        ).fetchone()
        if existing:
            raise HTTPException(409, "This payment was already recorded (duplicate submission).")

    # What this payment settles of the debt, and what it costs in exchange.
    # On an invoice in the company's own currency every figure here is the same
    # number the code has always used, so nothing about that path changes.
    try:
        s = denomination.settle(
            db,
            invoice_currency=_col(inv, "currency"),
            invoice_rate=_col(inv, "exchange_rate"),
            tender_currency=currency, tender_amount=data.amount,
            tender_rate=rate, on_date=_today())
    except denomination.RateUnavailable as e:
        raise HTTPException(400, str(e))

    total_paid = _payment_total(db, invoice_id)
    remaining  = money(float(inv["amount"]) - total_paid)

    # Measured against the OBLIGATION, not the cash. A euro invoice settled
    # when the euro has weakened brings in less cash than the claim was carried
    # at, and comparing the cash would refuse the payment that clears it.
    if s["obligation_base"] > remaining + 0.001:
        raise HTTPException(
            400,
            f"Payment ${s['obligation_base']:.2f} exceeds remaining balance "
            f"${remaining:.2f}",
        )

    if from_credit:
        if not inv["client_id"]:
            raise HTTPException(400, "This invoice has no customer to take credit from.")
        have = returns.customer_credit_balance(db, inv["client_id"])
        if s["obligation_base"] > have + 0.005:
            raise HTTPException(400, f"This customer has {have:,.2f} of credit; "
                                     f"{s['obligation_base']:,.2f} cannot be paid from it.")

    # A cash payment may be attributed to a specific cash drawer.
    drawer_id = data.cash_drawer_id if (data.method or "").strip().lower() == "cash" else None
    if drawer_id is not None and not db.execute(
        "SELECT 1 FROM cash_drawers WHERE id=?", (drawer_id,)).fetchone():
        raise HTTPException(400, "Cash drawer not found")

    pay_cur = db.execute(
        "INSERT INTO invoice_payments "
        "(invoice_id, amount, method, note, paid_at, idempotency_key, "
        " paid_currency, paid_amount, exchange_rate, cash_drawer_id, "
        " bank_account_id, txn_amount, fx_difference) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        # `amount` is the obligation settled, valued at the rate the invoice was
        # recognised at — so `amount - SUM(payments)` still reaches zero when
        # the customer has paid in full, in all forty places that ask.
        (invoice_id, s["obligation_base"], data.method, data.note, _now(),
         data.idempotency_key, currency, paid_amount, rate, drawer_id,
         data.bank_account_id, s["txn_settled"], s["fx_difference"]),
    )
    payment_id = pay_cur.lastrowid

    # Auto-post to the general ledger: cash-basis revenue recognition.
    # The cash account is selected by the tendered currency (F-5 audit fix):
    # USD payments hit "1000 Cash & Bank", LBP payments hit "1010 Cash — LBP".
    # Keeping them on distinct ledger lines is required by IAS 21 so each
    # monetary holding can be revalued at the spot rate at period end.
    accounting.post_entry(
        db,
        entry_date=_now()[:10],
        memo=f"Payment received — {inv['invoice_number']}",
        # On an invoice carrying a receivable this both converts the claim to
        # cash and earns the deferred revenue; on a legacy or POS invoice it
        # stays the original DR Cash / CR Revenue pair. Revenue is still
        # credited across accounts in proportion to the invoice's line mix, so
        # a service job's labour lands in 4100 and its parts in 4000.
        lines=accounting.payment_lines(
            db, invoice_id,
            # Where the money actually went, not where cash goes. A
            # transfer used to debit cash-on-hand, so the till was overstated
            # by every payment that never touched it and the bank account
            # showed nothing at all.
            cash_code=(accounting.code(db, "customer_credit") if from_credit else
                       accounting.money_account_for(
                           db, method=data.method, currency=currency,
                           bank_account_id=data.bank_account_id)),
            amount=s["cash_base"],
            obligation=s["obligation_base"],
            method_memo=f"{data.method} ({currency})",
        ),
        source_type="invoice_payment", source_id=payment_id, created_by=user["id"],
        branch_id=inv["branch_id"],
    )
    if from_credit:
        returns.spend_customer_credit(db, inv["client_id"], s["obligation_base"],
                                      payment_id=payment_id, note=inv["invoice_number"],
                                      user_id=user["id"])
    log_action(db, user, "payment", "invoice", invoice_id, inv["invoice_number"],
               {"amount": usd_amount, "method": data.method,
                "currency": currency, "paid_amount": paid_amount})

    new_paid   = money(total_paid + usd_amount)
    new_remain = money(float(inv["amount"]) - new_paid)
    new_status = _derive_status(float(inv["amount"]), new_paid)

    client_row = db.execute("SELECT name FROM clients WHERE id=?", (inv["client_id"],)).fetchone() if inv["client_id"] else None
    client_name = client_row["name"] if client_row else "Unknown client"

    if new_status == "Paid":
        notify(db, type="invoice_paid",
               title=f"Invoice {inv['invoice_number']} fully paid",
               body=f"{client_name} — ${float(inv['amount']):,.2f} received via {data.method}",
               msg="invoice_paid", params={"number": inv["invoice_number"], "client": client_name,
                                           "amount": float(inv["amount"]), "method": data.method},
               link=f"/invoices/{invoice_id}", entity_type="invoice", entity_id=invoice_id)
    else:
        notify(db, type="payment_received",
               title=f"Payment received on {inv['invoice_number']}",
               body=f"{client_name} — ${usd_amount:,.2f} via {data.method} · ${new_remain:,.2f} remaining",
               msg="payment_received", params={"number": inv["invoice_number"], "client": client_name,
                                               "amount": float(usd_amount), "method": data.method,
                                               "remaining": float(new_remain)},
               link=f"/invoices/{invoice_id}", entity_type="invoice", entity_id=invoice_id)

    db.commit()
    return {
        "message":    "Payment recorded",
        "total_paid": new_paid,
        "remaining":  new_remain,
        "status":     new_status,
    }

# ── List payments ─────────────────────────────────────────────────────────
@router.get("/{invoice_id}/payments")
def list_payments(
    invoice_id: int,
    user=Depends(require_perm("invoices", "view")),
    db: sqlite3.Connection = Depends(get_db),
):
    # Load the invoice first purely to branch-check it. Without this the
    # endpoint answered for ANY id, so a manager in one branch could read
    # another branch's payment history — amounts, methods and dates — even
    # though the invoice itself was hidden from them.
    inv = db.execute(
        "SELECT branch_id FROM invoices WHERE id = ? AND archived_at IS NULL",
        (invoice_id,),
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])

    rows = db.execute(
        "SELECT * FROM invoice_payments WHERE invoice_id = ? ORDER BY paid_at DESC",
        (invoice_id,),
    ).fetchall()
    return [dict(r) for r in rows]

# ── Delete payment ────────────────────────────────────────────────────────
@router.delete("/{invoice_id}/payments/{payment_id}")
def delete_payment(
    invoice_id: int,
    payment_id: int,
    user=Depends(require_perm("invoices", "delete")),
    db: sqlite3.Connection = Depends(get_db),
):
    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if inv["voided_at"]:
        raise HTTPException(400, "Cannot modify payments on a voided invoice.")

    row = db.execute(
        "SELECT * FROM invoice_payments WHERE id = ? AND invoice_id = ?",
        (payment_id, invoice_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Payment not found")
    check_payment_removable(db, inv, row)
    remove_payment(db, user, inv, row,
                   memo=f"Reversal — deleted payment on {inv['invoice_number']}")
    log_action(db, user, "delete_payment", "invoice", invoice_id,
               inv["invoice_number"], {"amount": float(row["amount"])})
    db.commit()
    return {"message": "Payment deleted"}


def check_payment_removable(db, inv, row) -> None:
    """Raise if this payment row cannot be taken off its invoice. Writes nothing.

    Kept apart from remove_payment so a caller removing several rows (voiding
    a customer payment that reached many invoices) can check them all before
    the first one is touched."""
    if inv["voided_at"]:
        raise HTTPException(400, f"Invoice {inv['invoice_number']} is voided; "
                                 "its payments cannot be changed.")
    _check_period_locked(db, str(row["paid_at"])[:7] + "-01")
    if row["method"] == returns.CREDIT_NOTE:
        raise HTTPException(409, f"This is credit note {row['note'] or ''} applied to the "
                                 "invoice. Void the credit note instead.")


def remove_payment(db, user, inv, row, *, memo: str) -> None:
    """Take one payment row off its invoice and reverse its ledger entry.
    Does not commit or write the audit log. Call check_payment_removable first."""
    if row["method"] == returns.CUSTOMER_CREDIT:
        returns.restore_customer_credit(db, inv["client_id"], float(row["amount"]),
                                        payment_id=row["id"], note=inv["invoice_number"],
                                        user_id=user["id"])
    # Reverse the ledger entry posted when this payment was recorded.
    accounting.reverse_source(db, "invoice_payment", row["id"],
                              memo=memo, created_by=user["id"])
    db.execute("DELETE FROM invoice_payments WHERE id = ?", (row["id"],))

# ── Receipt voucher (سند قبض) ─────────────────────────────────────────────
class PlanBody(BaseModel):
    count:        int
    start_date:   str
    frequency:    str = "monthly"       # monthly | quarterly | yearly
    first_amount: Optional[float] = None
    note:         Optional[str] = None


@router.post("/{invoice_id}/plan")
def create_plan(
    invoice_id: int,
    data: PlanBody,
    user=Depends(require_perm("invoices", "edit")),
    db: sqlite3.Connection = Depends(get_db),
):
    """Agree a payment schedule against this invoice.

    The schedule must sum to the invoice total, which `build_schedule`
    guarantees by putting the rounding residue on the final instalment. A plan
    that does not add up leaves a last instalment nobody can settle.

    Replacing an existing plan is allowed — renegotiation is normal — but not
    once money has arrived against it: the instalments already settled would be
    reinterpreted, and a customer who paid three of twelve would silently become
    a customer who paid one of four. Cancel or re-raise the invoice instead.
    """
    inv = db.execute("SELECT * FROM invoices WHERE id=? AND archived_at IS NULL",
                     (invoice_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if inv["voided_at"]:
        raise HTTPException(400, "A voided invoice cannot carry a payment plan.")

    # A plan on ONE invoice is always available. Splitting a single document
    # into agreed dates is how anybody sells anything of size, and refusing it
    # per customer got in the way of ordinary trade.
    #
    # `clients.allow_installments` is about something else: whether the
    # customer may put their whole ACCOUNT on terms, which is a standing credit
    # arrangement rather than one negotiation over one invoice. That gate lives
    # on the account payment.

    paid = _payment_total(db, invoice_id)
    if paid > 0.005 and db.execute(
            "SELECT 1 FROM invoice_installments WHERE invoice_id=?",
            (invoice_id,)).fetchone():
        raise HTTPException(
            409, "Payments have already been made against this plan. "
                 "Rebuilding it now would re-interpret what has been settled — "
                 "edit the instalments still to come instead.")

    try:
        rows = installments.build_schedule(
            inv["amount"], data.count, data.start_date,
            frequency=data.frequency, first_amount=data.first_amount)
    except ValueError as e:
        raise HTTPException(400, str(e))

    now = _now()
    db.execute("DELETE FROM invoice_installments WHERE invoice_id=?", (invoice_id,))
    for seq, due, amount in rows:
        db.execute(
            "INSERT INTO invoice_installments "
            "(invoice_id, seq, due_date, amount, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (invoice_id, seq, due, amount, data.note, now))

    # The invoice's own due date becomes the FINAL instalment, so anything still
    # reading a single date (an export, an older report) says the plan ends
    # then rather than claiming the whole balance was due on day one.
    db.execute("UPDATE invoices SET due_date=? WHERE id=?", (rows[-1][1], invoice_id))

    log_action(db, user, "plan", "invoice", invoice_id, inv["invoice_number"],
               {"count": len(rows), "first_due": rows[0][1], "last_due": rows[-1][1]})
    db.commit()
    return {"message": "Payment plan created",
            "installments": installments.plan_for(db, invoice_id, paid)}


@router.get("/{invoice_id}/plan")
def get_plan(
    invoice_id: int,
    user=Depends(require_perm("invoices", "view")),
    db: sqlite3.Connection = Depends(get_db),
):
    inv = db.execute("SELECT branch_id FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    plan = installments.plan_for(db, invoice_id, _payment_total(db, invoice_id))
    return {"installments": plan, "next_due": installments.next_due(plan)}


class InstalmentRow(BaseModel):
    due_date: str
    amount:   float
    note:     Optional[str] = None


class PlanEditBody(BaseModel):
    installments: List[InstalmentRow]


@router.patch("/{invoice_id}/plan")
def edit_plan(
    invoice_id: int,
    data: PlanEditBody,
    user=Depends(require_perm("invoices", "edit")),
    db: sqlite3.Connection = Depends(get_db),
):
    """Change the instalments still to come.

    Terms get renegotiated, and `POST /plan` cannot answer that once money has
    arrived: it regenerates the whole schedule from a count and a frequency, and
    since settlement is derived from cumulative paid against cumulative
    scheduled, regenerating re-reads what the customer has already settled.

    This states the rows instead. The part payments have already reached is
    frozen — what is past is a record of what happened — and everything after it
    can be moved, resized, split or merged, so long as the plan still sums to the
    invoice. Rows may be added or dropped, and are renumbered in the order they
    fall due.

    An overpaid invoice therefore freezes its whole schedule, and one whose total
    has dropped below what is already frozen admits no valid edit at all. Both
    say so by naming the two figures; the answer in either case is to remove the
    plan and agree a new one, which is a decision rather than an edit.

    No money moves. The schedule carries no accounting of its own (revenue is
    recognised on payment and split there), so this touches due dates and
    amounts on the agreement and nothing else. That is exactly why it is safe on
    a plan with payments against it when a rebuild is not.
    """
    inv = db.execute("SELECT * FROM invoices WHERE id=? AND archived_at IS NULL",
                     (invoice_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if inv["voided_at"]:
        raise HTTPException(400, "A voided invoice cannot carry a payment plan.")

    existing = db.execute(
        "SELECT id, seq, due_date, amount, note FROM invoice_installments "
        "WHERE invoice_id=? ORDER BY seq", (invoice_id,)).fetchall()
    if not existing:
        raise HTTPException(
            404, "This invoice has no payment plan to edit. Set one up first.")

    paid = _payment_total(db, invoice_id)
    try:
        rows = installments.validate_edit(
            existing, [r.model_dump() for r in data.installments],
            paid, inv["amount"])
    except ValueError as e:
        raise HTTPException(400, str(e))

    now = _now()
    # Replace wholesale rather than diffing: the rows carry no identity anything
    # else refers to (no payment points at an instalment — allocation is
    # derived), so a rewrite inside one transaction is the simple correct move.
    db.execute("DELETE FROM invoice_installments WHERE invoice_id=?", (invoice_id,))
    for seq, due, amount, note in rows:
        db.execute(
            "INSERT INTO invoice_installments "
            "(invoice_id, seq, due_date, amount, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (invoice_id, seq, due, amount, note, now))

    # As on creation: anything still reading a single date says the plan ends
    # when the last instalment falls, not that it was all due on day one.
    db.execute("UPDATE invoices SET due_date=? WHERE id=?", (rows[-1][1], invoice_id))

    log_action(db, user, "plan_edited", "invoice", invoice_id, inv["invoice_number"],
               {"was": [{"due_date": str(r["due_date"])[:10],
                         "amount": float(r["amount"])} for r in existing],
                "now": [{"due_date": d, "amount": a} for _s, d, a, _n in rows]})
    db.commit()
    return {"message": "Payment plan updated",
            "installments": installments.plan_for(db, invoice_id, paid)}


@router.delete("/{invoice_id}/plan")
def delete_plan(
    invoice_id: int,
    user=Depends(require_perm("invoices", "edit")),
    db: sqlite3.Connection = Depends(get_db),
):
    """Drop the schedule. The invoice and its payments are untouched — only the
    agreement about WHEN goes away, so the balance reverts to being due on the
    invoice's own date."""
    inv = db.execute("SELECT invoice_number, branch_id FROM invoices WHERE id=?",
                     (invoice_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    if _payment_total(db, invoice_id) > 0.005:
        raise HTTPException(
            409, "Payments have been made against this plan; removing it would "
                 "leave them unexplained.")
    db.execute("DELETE FROM invoice_installments WHERE invoice_id=?", (invoice_id,))
    log_action(db, user, "plan_removed", "invoice", invoice_id, inv["invoice_number"])
    db.commit()
    return {"message": "Payment plan removed"}


@router.post("/{invoice_id}/receipt-voucher")
def issue_receipt_voucher(
    invoice_id: int,
    user=Depends(require_perm("invoices", "view")),
    db: sqlite3.Connection = Depends(get_db),
):
    """The number for this invoice's receipt voucher, allocating it on first use.

    The SAME number every time, by design. A voucher states what has been paid
    on its invoice to date, so it is one document that gets reprinted as
    instalments arrive — not a new one per printing. Minting a fresh number each
    time would leave a customer who paid 100 and then 150 holding vouchers
    reading 100 and 250: receipts for 350 against 250 received. UNIQUE(invoice_id)
    makes that unrepresentable; this handler simply returns what is already there.

    `view` rather than a write permission: printing the receipt for an invoice
    you are already allowed to open should not need more, and the UNIQUE bounds
    what the write can do to one row per invoice.
    """
    inv = db.execute(
        "SELECT i.*, c.name AS client_name FROM invoices i "
        "LEFT JOIN clients c ON i.client_id = c.id WHERE i.id = ?",
        (invoice_id,)).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])

    # Both refusals name the reason: "cannot issue" with no cause is the kind of
    # message that turns into a support call.
    if inv["voided_at"]:
        raise HTTPException(
            400, "This invoice is voided — a receipt cannot be issued against it.")
    paid = _payment_total(db, invoice_id)
    if paid <= 0:
        raise HTTPException(
            400, "No payment has been recorded on this invoice yet, so there is "
                 "nothing to receipt.")

    row = db.execute("SELECT number FROM receipt_vouchers WHERE invoice_id = ?",
                     (invoice_id,)).fetchone()
    if row:
        return {"number": row["number"], "issued": False}

    from utils import get_setting
    prefix = get_setting(db, "receipt_voucher_prefix") or "RV-"
    # Derived from the row's own id, exactly as invoice numbers are: unique by
    # construction under AUTOINCREMENT, so two concurrent issues cannot collide
    # on a number the way a MAX()+1 read-then-write would.
    cur = db.execute(
        "INSERT INTO receipt_vouchers (invoice_id, number, created_by, created_at) "
        "VALUES (?, ?, ?, ?)",
        (invoice_id, "__pending__", user["id"], _now()))
    voucher_id = cur.lastrowid
    number = f"{prefix}{datetime.utcnow().year}-{voucher_id:04d}"
    db.execute("UPDATE receipt_vouchers SET number=? WHERE id=?", (number, voucher_id))

    log_action(db, user, "issue_receipt_voucher", "invoice", invoice_id,
               inv["invoice_number"], {"number": number, "amount": money(paid)})
    db.commit()
    return {"number": number, "issued": True}

# ── Archive invoice (only for draft invoices with zero payments) ──────────
@router.patch("/{invoice_id}/archive")
def archive_invoice(
    invoice_id: int,
    user=Depends(require_perm("invoices", "delete")),
    db: sqlite3.Connection = Depends(get_db),
):
    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    # Void first, then archive. The archive is where cancelled documents go,
    # so nothing in it is still counting towards a customer's balance — which
    # is the failure this replaces: an invoice could be hidden from the list
    # while its money went on being owed, and the only sign was a total that
    # nobody could account for.
    #
    # This supersedes the old "not while it has payments" rule. That existed to
    # stop exactly the same thing, but it also refused a document that had been
    # properly voided, which is the one case that should be allowed.
    if not inv["voided_at"]:
        raise HTTPException(
            400,
            "Void this invoice before archiving it. An invoice that has not "
            "been voided still counts towards the customer's balance, and "
            "archiving would only hide it.")
    now = _now()
    db.execute(
        "UPDATE invoices SET archived_at=?, archive_reason='Archived' WHERE id=?",
        (now, invoice_id)
    )
    log_action(db, user, "archive", "invoice", invoice_id, inv["invoice_number"])
    db.commit()
    return {"message": "Invoice archived"}

@router.patch("/{invoice_id}/unarchive")
def unarchive_invoice(
    invoice_id: int,
    user=Depends(require_perm("invoices", "edit")),
    db: sqlite3.Connection = Depends(get_db),
):
    inv = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND archived_at IS NOT NULL", (invoice_id,)
    ).fetchone()
    if not inv:
        raise HTTPException(404, "Invoice not found in archives")
    # Branch scoping. Without this a manager in one branch could reach a
    # record belonging to another: the list is filtered, but an id in the
    # URL was not checked. 404 (not 403) so ids cannot be probed.
    branch_access.assert_can_view_branch(user, db, inv["branch_id"])
    db.execute("UPDATE invoices SET archived_at=NULL, archive_reason=NULL WHERE id=?", (invoice_id,))
    log_action(db, user, "unarchive", "invoice", invoice_id, inv["invoice_number"])
    db.commit()
    return {"message": "Invoice restored from archive"}
