"""Updating existing clients from a spreadsheet.

A customer list sent back with addresses filled in must change those clients,
not add them a second time, and must not touch anything it was not asked to.
"""
import uuid

import pytest


@pytest.fixture
def c(make_client):
    return make_client("superadmin")


def _name(prefix="Client"):
    return f"{prefix} {uuid.uuid4().hex[:6]}"


def _client(c, **fields):
    fields.setdefault("name", _name())
    r = c.post("/api/clients/", json=fields)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _get(c, cid):
    return c.get(f"/api/clients/{cid}").json()


def _validate(c, rows):
    r = c.post("/api/imports/clients/validate", json={"mode": "update", "rows": rows})
    assert r.status_code == 200, r.text
    return r.json()


def _commit(c, rows):
    r = c.post("/api/imports/clients/commit", json={"mode": "update", "rows": rows})
    assert r.status_code == 200, r.text
    return r.json()


def _count(c):
    return len(c.get("/api/clients/").json())


def test_an_address_is_filled_in_and_nothing_else_moves(c):
    cid = _client(c, phone="03-111111", email="a@x.test", notes="VIP")
    name = _get(c, cid)["name"]
    before = _count(c)

    preview = _validate(c, [{"name": name.upper() + "  ", "address": "Hamra, Beirut", "phone": ""}])
    row = preview["rows"][0]
    assert preview["update"] == 1 and row["status"] == "update" and row["matched_by"] == "name"
    assert row["changes"] == [{"field": "address", "label": "Address", "old": None, "new": "Hamra, Beirut"}]
    assert _get(c, cid)["address"] is None, "the preview writes nothing"

    res = _commit(c, [{"name": name, "address": "Hamra, Beirut", "phone": ""}])
    assert res["updated"] == 1
    after = _get(c, cid)
    assert after["address"] == "Hamra, Beirut"
    assert (after["phone"], after["email"], after["notes"]) == ("03-111111", "a@x.test", "VIP"), \
        "a blank cell is no change, never an erase"
    assert _count(c) == before, "nobody added"


def test_matching_by_id_may_also_correct_the_name(c):
    cid = _client(c, name=_name("Old"))
    new = _name("New")
    res = _commit(c, [{"id": str(cid), "name": new, "phone": "71-000000"}])
    assert res["updated"] == 1
    assert (_get(c, cid)["name"], _get(c, cid)["phone"]) == (new, "71-000000")
    # The export writes numbers; a spreadsheet may hand the ID back as 12.0.
    assert _validate(c, [{"id": f"{cid}.0", "address": "Tyre"}])["rows"][0]["client_id"] == cid


def test_invoices_and_balance_stay_with_the_client(c):
    cid = _client(c)
    inv = c.post("/api/invoices/", json={"client_id": cid, "items": [
        {"name": "Goods", "quantity": 1, "unit_price": 500}]})
    assert inv.status_code == 200, inv.text
    owed = _get(c, cid)["stats"]["outstanding"]
    _commit(c, [{"id": cid, "address": "Saida"}])
    after = _get(c, cid)
    assert after["address"] == "Saida"
    assert after["stats"]["outstanding"] == owed and len(after["invoices"]) == 1


def test_an_unknown_client_is_reported_not_created(c):
    before = _count(c)
    res = _commit(c, [{"name": _name("Nobody"), "address": "X"}, {"id": 99999999, "address": "Y"}])
    assert res["updated"] == 0 and res["not_found"] == 2
    assert _count(c) == before


def test_a_shared_name_is_refused_rather_than_guessed(c):
    name = _name("Twin")
    a, b = _client(c, name=name), _client(c, name=name)
    row = _validate(c, [{"name": name, "address": "Jounieh"}])["rows"][0]
    assert row["status"] == "error" and "ID" in row["errors"][0]
    _commit(c, [{"name": name, "address": "Jounieh"}])
    assert _get(c, a)["address"] is None and _get(c, b)["address"] is None
    # With the ID it is unambiguous.
    assert _commit(c, [{"id": b, "address": "Jounieh"}])["updated"] == 1
    assert _get(c, b)["address"] == "Jounieh" and _get(c, a)["address"] is None


def test_the_same_client_twice_in_one_sheet_is_refused(c):
    cid = _client(c)
    rows = _validate(c, [{"id": cid, "address": "A"}, {"id": cid, "address": "B"}])["rows"]
    assert [r["status"] for r in rows] == ["update", "error"]


def test_an_archived_client_is_not_updated(c):
    cid = _client(c)
    assert c.patch(f"/api/clients/{cid}/archive", json={"reason": "x"}).status_code == 200
    res = _commit(c, [{"id": cid, "address": "Zahle"}])
    assert res["updated"] == 0 and res["failed"] == 1
    assert c.get("/api/clients/", params={"archived": "only"}).status_code == 200


def test_nothing_to_change_is_unchanged(c):
    cid = _client(c, address="Tyre")
    assert _validate(c, [{"id": cid, "address": " Tyre "}])["rows"][0]["status"] == "unchanged"


def test_a_bad_value_is_refused_for_that_row_only(c):
    ok, bad = _client(c), _client(c)
    res = _commit(c, [{"id": ok, "address": "Batroun"}, {"id": "abc", "address": "Byblos"}])
    assert res["updated"] == 1 and res["failed"] == 1
    assert _get(c, ok)["address"] == "Batroun" and _get(c, bad)["address"] is None


def test_update_needs_edit_rights_and_exists_only_for_clients(c, make_client):
    viewer = make_client("Auditor")   # reads everything, edits nothing
    r = viewer.post("/api/imports/clients/validate", json={"mode": "update", "rows": [{"id": 1}]})
    assert r.status_code == 403
    r = c.post("/api/imports/suppliers/validate", json={"mode": "update", "rows": []})
    assert r.status_code == 400
    s = c.get("/api/imports/clients/schema", params={"mode": "update"}).json()
    assert [f["key"] for f in s["fields"]][:2] == ["id", "name"]
    assert not any(f.get("required") for f in s["fields"])


def test_create_mode_is_unchanged(c):
    name = _name("Fresh")
    assert c.post("/api/imports/clients/commit", json={"rows": [{"name": name}]}).json()["created"] == 1
