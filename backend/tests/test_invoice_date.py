"""An invoice's issue date can be chosen when it is raised and changed later.

The date is not a label: the receivable and the cost of goods are booked on it,
reports count the sale in its month, and period locks protect it. So a new
date moves those entries with it (reversed on their old date, posted again on
the new one), and is refused where it would break the books: a locked or
closed period on either side, a future day, a date after money or goods
already came back against the invoice, or a till sale.
"""
import uuid
from datetime import datetime, timedelta

import pytest

pytestmark = pytest.mark.critical


@pytest.fixture
def c(make_client):
    return make_client("superadmin")


def _day(offset):
    return (datetime.utcnow() + timedelta(days=offset)).strftime("%Y-%m-%d")


def _zero(c):
    rows = c.get("/api/tax-rates/").json()
    rows = rows if isinstance(rows, list) else rows.get("rows", [])
    return next(r["id"] for r in rows if r.get("tax_type") == "zero")


def _client(c):
    return c.post("/api/clients/", json={"name": "Dated Co " + uuid.uuid4().hex[:6]}).json()["id"]


def _invoice(c, *, date=None, price=100, item=None, deduct=None):
    line = {"name": "Work", "quantity": 1, "unit_price": price, "tax_rate_id": _zero(c)}
    if item:
        line["inventory_id"] = item
    body = {"client_id": _client(c), "items": [line]}
    if date:
        body["invoice_date"] = date
    if deduct is not None:
        body["deduct_stock"] = deduct
    return c.post("/api/invoices/", json=body)


def _edit(c, iid, **changes):
    full = c.get(f"/api/invoices/{iid}").json()
    body = {"client_id": full["client_id"], "due_date": full["due_date"],
            "notes": full.get("notes"), "version": full["version"],
            "amount": full["subtotal"],
            "items": [{"name": i["name"], "quantity": i["quantity"],
                       "unit_price": i["unit_price"], "tax_rate_id": i.get("tax_rate_id"),
                       "inventory_id": i.get("inventory_id")} for i in full["items"]],
            "deduct_stock": bool(full.get("stock_deducted_at"))}
    body.update(changes)
    return c.put(f"/api/invoices/{iid}", json=body)


def _entries(db, source_type, iid):
    return [dict(r) for r in db.execute(
        "SELECT id, entry_date, status, reversed_by, total_debit FROM journal_entries "
        "WHERE source_type=? AND source_id=? ORDER BY id", (source_type, iid)).fetchall()]


def _live(db, source_type, iid):
    live = [e for e in _entries(db, source_type, iid)
            if e["status"] == "posted" and not e["reversed_by"]]
    assert len(live) <= 1
    return live[0] if live else None


def _created(db, iid):
    return str(db.execute("SELECT created_at FROM invoices WHERE id=?",
                          (iid,)).fetchone()["created_at"])[:10]


# ── Raising an invoice with a date ──────────────────────────────────────────
def test_an_invoice_raised_with_an_earlier_date_is_booked_on_it(c, db):
    day = _day(-12)
    r = _invoice(c, date=day)
    assert r.status_code == 200, r.text
    iid = r.json()["id"]
    assert _created(db, iid) == day
    assert str(_live(db, "invoice", iid)["entry_date"])[:10] == day
    # The default due date runs from the issue date, not from today.
    terms = db.execute("SELECT value FROM settings WHERE key='payment_terms_days'").fetchone()
    days = int(terms["value"]) if terms else 15
    due = c.get(f"/api/invoices/{iid}").json()["due_date"]
    assert str(due)[:10] == (datetime.strptime(day, "%Y-%m-%d")
                             + timedelta(days=days)).strftime("%Y-%m-%d")


def test_no_date_means_today_as_before(c, db):
    r = _invoice(c)
    assert r.status_code == 200, r.text
    assert _created(db, r.json()["id"]) == _day(0)


@pytest.mark.parametrize("bad", [_day(5), "2026-13-01", "yesterday", "1990-01-01"])
def test_a_future_or_malformed_date_is_refused(c, bad):
    r = _invoice(c, date=bad)
    assert r.status_code == 400, r.text


def test_a_backdated_invoice_takes_its_cost_on_that_date(c, db):
    item = c.post("/api/inventory/", json={"name": "Dated bolt " + uuid.uuid4().hex[:5],
                                           "quantity": 10, "unit_cost": 4,
                                           "sale_price": 10}).json()["id"]
    day = _day(-3)
    r = _invoice(c, date=day, item=item, deduct=True)
    assert r.status_code == 200, r.text
    assert str(_live(db, "invoice_cogs", r.json()["id"])["entry_date"])[:10] == day


# ── Changing the date ───────────────────────────────────────────────────────
def test_changing_the_date_moves_the_receivable(c, db):
    iid = _invoice(c, date=_day(-2)).json()["id"]
    before = _live(db, "invoice", iid)
    new = _day(-9)
    r = _edit(c, iid, invoice_date=new)
    assert r.status_code == 200, r.text
    assert _created(db, iid) == new

    old = db.execute("SELECT status, reversed_by FROM journal_entries WHERE id=?",
                     (before["id"],)).fetchone()
    assert old["status"] == "reversed"
    rev = db.execute("SELECT entry_date, total_debit FROM journal_entries WHERE id=?",
                     (old["reversed_by"],)).fetchone()
    # Reversed on its own day, so that day nets to nothing.
    assert str(rev["entry_date"])[:10] == _day(-2)
    now = _live(db, "invoice", iid)
    assert str(now["entry_date"])[:10] == new
    assert round(now["total_debit"], 2) == round(before["total_debit"], 2) == 100

    log = db.execute("SELECT detail FROM audit_log WHERE module='invoice' "
                     "AND record_id=? ORDER BY id DESC LIMIT 1", (str(iid),)).fetchone()
    assert new in str(log["detail"]) and _day(-2) in str(log["detail"])


def test_moving_it_later_works_too_and_keeps_one_live_entry(c, db):
    iid = _invoice(c, date=_day(-20)).json()["id"]
    assert _edit(c, iid, invoice_date=_day(-15)).status_code == 200
    assert _edit(c, iid, invoice_date=_day(-1)).status_code == 200
    assert str(_live(db, "invoice", iid)["entry_date"])[:10] == _day(-1)
    live_total = sum(e["total_debit"] for e in _entries(db, "invoice", iid)
                     if e["status"] == "posted" and not e["reversed_by"])
    assert round(live_total, 2) == 100


def test_leaving_the_date_out_changes_nothing(c, db):
    iid = _invoice(c, date=_day(-4)).json()["id"]
    je = _live(db, "invoice", iid)["id"]
    r = _edit(c, iid, notes="just a note")
    assert r.status_code == 200, r.text
    assert _created(db, iid) == _day(-4)
    assert _live(db, "invoice", iid)["id"] == je


def test_changing_the_date_and_the_amount_together(c, db):
    iid = _invoice(c, date=_day(-3)).json()["id"]
    full = c.get(f"/api/invoices/{iid}").json()
    items = [{"name": "Work", "quantity": 1, "unit_price": 250,
              "tax_rate_id": full["items"][0].get("tax_rate_id")}]
    r = _edit(c, iid, invoice_date=_day(-8), items=items, amount=250)
    assert r.status_code == 200, r.text
    now = _live(db, "invoice", iid)
    assert str(now["entry_date"])[:10] == _day(-8)
    assert round(now["total_debit"], 2) == 250


def test_the_cost_of_goods_moves_but_the_stock_history_does_not(c, db):
    item = c.post("/api/inventory/", json={"name": "Moved bolt " + uuid.uuid4().hex[:5],
                                           "quantity": 10, "unit_cost": 4,
                                           "sale_price": 10}).json()["id"]
    iid = _invoice(c, date=_day(-1), item=item, deduct=True).json()["id"]
    moves = [dict(r) for r in db.execute(
        "SELECT id, created_at FROM stock_movements WHERE inventory_id=? ORDER BY id",
        (item,)).fetchall()]
    r = _edit(c, iid, invoice_date=_day(-6))
    assert r.status_code == 200, r.text
    assert str(_live(db, "invoice_cogs", iid)["entry_date"])[:10] == _day(-6)
    after = [dict(r) for r in db.execute(
        "SELECT id, created_at FROM stock_movements WHERE inventory_id=? ORDER BY id",
        (item,)).fetchall()]
    # Saving an edit puts the goods back and takes them again (as any edit
    # does); what must not happen is the existing history being re-dated.
    assert after[:len(moves)] == moves
    assert all(str(m["created_at"])[:10] == _day(0) for m in after[len(moves):])
    assert float(c.get(f"/api/inventory/{item}").json()["quantity"]) == 9


def test_the_date_cannot_pass_a_payment(c, db):
    iid = _invoice(c, date=_day(-20)).json()["id"]
    r = c.post(f"/api/invoices/{iid}/payments", json={
        "amount": 40, "currency": "USD", "method": "Cash",
        "idempotency_key": str(uuid.uuid4())})
    assert r.status_code == 200, r.text
    db.execute("UPDATE invoice_payments SET paid_at=? WHERE invoice_id=?",
               (_day(-10) + " 09:00:00", iid))
    db.commit()
    r = _edit(c, iid, invoice_date=_day(-5))
    assert r.status_code == 400 and "payment" in r.text.lower()
    assert _created(db, iid) == _day(-20)
    # Earlier is fine, and a part-paid invoice can still be re-dated.
    r = _edit(c, iid, invoice_date=_day(-25))
    assert r.status_code == 200, r.text
    assert _created(db, iid) == _day(-25)


def test_a_locked_period_stops_the_move_either_way(c, db):
    # A month nobody else's test touches.
    db.execute("INSERT INTO accounting_periods (year, month, locked_at) VALUES (?,?,?)",
               (2004, 5, "2026-01-01 00:00:00"))
    db.commit()
    try:
        iid = _invoice(c, date=_day(-2)).json()["id"]
        je = _live(db, "invoice", iid)["id"]
        r = _edit(c, iid, invoice_date="2004-05-10")
        assert r.status_code == 400 and "locked" in r.text.lower()
        assert _created(db, iid) == _day(-2)
        assert _live(db, "invoice", iid)["id"] == je, "a refusal must change nothing"
        # Nor can a new invoice be raised into it.
        r = _invoice(c, date="2004-05-11")
        assert r.status_code == 400 and "locked" in r.text.lower()
    finally:
        db.execute("DELETE FROM accounting_periods WHERE year=2004 AND month=5")
        db.commit()


def test_an_invoice_in_a_locked_period_cannot_be_moved_out(c, db):
    r = _invoice(c, date="2004-06-15")
    assert r.status_code == 200, r.text
    iid = r.json()["id"]
    db.execute("INSERT INTO accounting_periods (year, month, locked_at) VALUES (?,?,?)",
               (2004, 6, "2026-01-01 00:00:00"))
    db.commit()
    try:
        r = _edit(c, iid, invoice_date=_day(-1))
        assert r.status_code == 400 and "locked" in r.text.lower()
        assert _created(db, iid) == "2004-06-15"
    finally:
        db.execute("DELETE FROM accounting_periods WHERE year=2004 AND month=6")
        db.commit()


def test_someone_without_edit_rights_cannot_move_it(c, make_client, db):
    iid = _invoice(c, date=_day(-2)).json()["id"]
    viewer = make_client("Auditor")
    full = c.get(f"/api/invoices/{iid}").json()
    r = viewer.put(f"/api/invoices/{iid}", json={
        "client_id": full["client_id"], "version": full["version"],
        "invoice_date": _day(-7), "items": []})
    assert r.status_code == 403
    assert _created(db, iid) == _day(-2)
