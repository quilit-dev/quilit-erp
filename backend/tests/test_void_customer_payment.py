"""Voiding a payment taken against a customer.

One payment from the customer page lands on several invoices, as one row per
invoice. Recorded wrongly (2,200 typed for 2,000), it had no single undo: each
slice had to be deleted invoice by invoice, and the payment itself stayed in
the history at the wrong figure with a receipt that could still be printed.

Voiding takes every slice off, reverses each ledger entry, and keeps the
payment marked voided. It is all or nothing.
"""
import uuid

import pytest

pytestmark = pytest.mark.critical


@pytest.fixture
def client(as_role):
    return as_role("superadmin")


def _customer(client, **kw):
    return client.post("/api/clients/", json={"name": "Void Co " + uuid.uuid4().hex[:6],
                                              **kw}).json()["id"]


def _invoice(client, cid, amount, due):
    r = client.post("/api/invoices/", json={
        "client_id": cid, "amount": 0, "due_date": due,
        "items": [{"name": "Goods", "quantity": 1, "unit_price": amount}]}).json()
    return r.get("invoice_id") or r.get("id")


def _pay(client, cid, amount, **kw):
    body = {"amount": amount, "method": "Cash", "currency": "USD",
            "idempotency_key": str(uuid.uuid4()), **kw}
    return client.post(f"/api/clients/{cid}/payments", json=body)


def _owing(client, inv):
    return client.get(f"/api/invoices/{inv}").json()["remaining"]


def _payments(client, cid):
    return client.get(f"/api/clients/{cid}/payments").json()


def _void(client, pid, reason="Typed 2,200 instead of 2,000"):
    return client.post(f"/api/clients/payments/{pid}/void", json={"reason": reason})


def _live_payment_entries(db, pid):
    return db.execute(
        "SELECT COUNT(*) AS n FROM journal_entries je "
        "JOIN invoice_payments ip ON ip.id = je.source_id "
        "WHERE je.source_type='invoice_payment' AND ip.customer_payment_id=? "
        "AND je.status='posted' AND je.reversed_by IS NULL", (pid,)).fetchone()["n"]


def test_voiding_takes_every_slice_off_and_reverses_the_ledger(client, db):
    cid = _customer(client)
    a = _invoice(client, cid, 1500, "2026-01-31")
    b = _invoice(client, cid, 1500, "2026-02-28")
    r = _pay(client, cid, 2200)
    assert r.status_code == 200, r.text
    pid = r.json()["payment_id"]
    assert _owing(client, a) == pytest.approx(0)
    assert _owing(client, b) == pytest.approx(800)
    rows = [dict(x) for x in db.execute(
        "SELECT id FROM invoice_payments WHERE customer_payment_id=?", (pid,))]
    assert len(rows) == 2

    r = _void(client, pid)
    assert r.status_code == 200, r.text
    assert _owing(client, a) == pytest.approx(1500)
    assert _owing(client, b) == pytest.approx(1500)
    assert db.execute("SELECT COUNT(*) AS n FROM invoice_payments WHERE customer_payment_id=?",
                      (pid,)).fetchone()["n"] == 0
    # Each slice's ledger entry is reversed, none left live.
    for row in rows:
        je = db.execute("SELECT status, reversed_by FROM journal_entries "
                        "WHERE source_type='invoice_payment' AND source_id=?",
                        (row["id"],)).fetchone()
        assert je["status"] == "reversed" and je["reversed_by"]

    # The payment stays in the history, marked, with the reason.
    p = next(x for x in _payments(client, cid) if x["id"] == pid)
    assert p["voided_at"] and p["void_reason"] == "Typed 2,200 instead of 2,000"
    assert p["allocated"] == []

    log = db.execute("SELECT detail FROM audit_log WHERE action='void_payment' "
                     "ORDER BY id DESC LIMIT 1").fetchone()
    assert "2200" in str(log["detail"]).replace(",", "").replace(".0", "")


def test_then_the_right_amount_can_be_recorded(client):
    cid = _customer(client)
    a = _invoice(client, cid, 2500, "2026-01-31")
    pid = _pay(client, cid, 2200).json()["payment_id"]
    assert _void(client, pid).status_code == 200
    assert _pay(client, cid, 2000).status_code == 200
    assert _owing(client, a) == pytest.approx(500)


def test_a_reason_is_required(client):
    cid = _customer(client)
    _invoice(client, cid, 100, "2026-01-31")
    pid = _pay(client, cid, 100).json()["payment_id"]
    r = client.post(f"/api/clients/payments/{pid}/void", json={"reason": "   "})
    assert r.status_code == 422


def test_it_cannot_be_voided_twice(client):
    cid = _customer(client)
    _invoice(client, cid, 100, "2026-01-31")
    pid = _pay(client, cid, 100).json()["payment_id"]
    assert _void(client, pid).status_code == 200
    r = _void(client, pid)
    assert r.status_code == 400 and "already" in r.text.lower()


def test_a_locked_month_stops_it_and_nothing_moves(client, db):
    cid = _customer(client)
    a = _invoice(client, cid, 300, "2026-01-31")
    pid = _pay(client, cid, 300).json()["payment_id"]
    # Put the payment in a month nobody else's test uses, then lock it.
    db.execute("UPDATE invoice_payments SET paid_at='2003-07-10 10:00:00' "
               "WHERE customer_payment_id=?", (pid,))
    db.execute("INSERT INTO accounting_periods (year, month, locked_at) VALUES (?,?,?)",
               (2003, 7, "2026-01-01 00:00:00"))
    db.commit()
    try:
        r = _void(client, pid)
        assert r.status_code == 400 and "locked" in r.text.lower()
        assert _owing(client, a) == pytest.approx(0)
        assert _live_payment_entries(db, pid) == 1
        assert not next(x for x in _payments(client, cid) if x["id"] == pid)["voided_at"]
    finally:
        db.execute("DELETE FROM accounting_periods WHERE year=2003 AND month=7")
        db.commit()


def test_all_or_nothing_when_one_invoice_is_voided(client, db):
    cid = _customer(client)
    a = _invoice(client, cid, 100, "2026-01-31")
    b = _invoice(client, cid, 100, "2026-02-28")
    pid = _pay(client, cid, 150).json()["payment_id"]
    r = client.patch(f"/api/invoices/{b}/void", json={"reason": "wrong customer"})
    assert r.status_code == 200, r.text
    r = _void(client, pid)
    assert r.status_code == 400 and "voided" in r.text.lower()
    # The slice on the live invoice was not touched either.
    assert _owing(client, a) == pytest.approx(0)
    assert not next(x for x in _payments(client, cid) if x["id"] == pid)["voided_at"]


def test_a_plan_agreed_with_the_payment_must_be_cancelled_first(client):
    cid = _customer(client, allow_installments=True)
    _invoice(client, cid, 1000, "2026-01-31")
    r = _pay(client, cid, 200, installment_plan={"count": 4, "start_date": "2099-01-01"})
    assert r.status_code == 200, r.text
    r = _void(client, r.json()["payment_id"])
    assert r.status_code == 409 and "plan" in r.text.lower()


def test_a_voided_payment_gets_no_new_receipt_but_an_old_one_says_void(client):
    cid = _customer(client)
    _invoice(client, cid, 100, "2026-01-31")
    _invoice(client, cid, 100, "2026-02-28")
    fresh = _pay(client, cid, 100).json()["payment_id"]
    printed = _pay(client, cid, 100).json()["payment_id"]
    v = client.post(f"/api/clients/payments/{printed}/voucher").json()
    assert v["number"]

    assert _void(client, fresh).status_code == 200
    assert _void(client, printed).status_code == 200
    assert client.post(f"/api/clients/payments/{fresh}/voucher").status_code == 409
    again = client.post(f"/api/clients/payments/{printed}/voucher").json()
    assert again["number"] == v["number"] and again["voided_at"]


def test_someone_without_delete_rights_cannot_void(client, as_role):
    cid = _customer(client)
    _invoice(client, cid, 100, "2026-01-31")
    pid = _pay(client, cid, 100).json()["payment_id"]
    r = _void(as_role("Auditor"), pid)
    assert r.status_code == 403


def test_deleting_one_invoice_payment_still_works(client):
    """The single-payment delete now shares its steps with the void."""
    cid = _customer(client)
    inv = _invoice(client, cid, 100, "2026-01-31")
    r = client.post(f"/api/invoices/{inv}/payments", json={
        "amount": 40, "currency": "USD", "method": "Cash",
        "idempotency_key": str(uuid.uuid4())})
    assert r.status_code == 200, r.text
    pay_id = client.get(f"/api/invoices/{inv}/payments").json()[0]["id"]
    assert client.delete(f"/api/invoices/{inv}/payments/{pay_id}").status_code == 200
    assert _owing(client, inv) == pytest.approx(100)
