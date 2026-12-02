"""Updating existing clients from a spreadsheet.

The ordinary import only ever CREATES. Run it again on a list of customers who
are already in the system and every one of them is added a second time. This
is the other direction: a sheet of corrections (an address filled in, a new
phone number) applied to the clients who already exist, without creating,
deleting or re-creating anybody, so their invoices, payments, balances and
history stay exactly where they are.

The rules, each chosen so a careless sheet cannot do damage:

* A row finds its client by **ID** when the sheet has an ID column (the
  Clients export carries one), otherwise by **name**, ignoring capitals and
  extra spaces. A name two live clients share is refused rather than guessed:
  the row says so and asks for the ID.
* Only cells with something in them change anything. A blank cell means "no
  change", never "erase", so a sheet with only names and addresses leaves
  every phone, email and note alone.
* The name itself changes only when the row was matched by ID. Matched by
  name, the name IS the key and cannot also be the new value.
* A row that matches no one is reported and skipped. Update mode never adds a
  client; that is what the ordinary import is for.
* Archived clients are not updated: restore one first. Two rows aiming at the
  same client are refused, since one would silently overwrite the other.
* Every change goes through the client edit route itself, so it is validated
  and written to the audit log exactly as a change made by hand.

`plan()` is read-only and is what the preview shows; `apply()` re-plans
against the database as it stands at that moment, so a client edited between
preview and import is judged on its current values.
"""
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import ValidationError

from routers.clients import ClientCreate, update_client

# What a sheet may change. Name is handled separately (ID matches only).
FIELDS = ("company", "phone", "email", "address", "type", "notes", "financial_id")
LABELS = {"name": "Name", "company": "Company", "phone": "Phone", "email": "Email",
          "address": "Address", "type": "Type", "notes": "Notes",
          "financial_id": "Financial ID"}

# The columns the wizard offers in update mode.
SCHEMA = [
    {"key": "id", "label": "ID", "hint": "Client ID from the Clients export — the surest match"},
    {"key": "name", "label": "Name", "hint": "Used to find the client when there is no ID"},
    *({"key": k, "label": LABELS[k]} for k in FIELDS),
]

# Everything ClientCreate carries, so an update rewrites each field with its
# current value unless the sheet changes it.
_MODEL_FIELDS = ("name", "company", "phone", "email", "address", "type", "notes",
                 "financial_id", "preferred_currency", "vat_status", "allow_installments",
                 "default_installment_count", "default_installment_frequency")


def _norm_name(v: Any) -> str:
    return " ".join(str(v or "").lower().split())


def _cell(v: Any) -> Optional[str]:
    """A cell's text, or None when it is blank (blank means 'no change')."""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _as_id(v: Any) -> Tuple[Optional[int], bool]:
    """(id, ok). A blank cell is (None, True); '12' and '12.0' are 12."""
    s = _cell(v)
    if s is None:
        return None, True
    try:
        f = float(s)
    except ValueError:
        return None, False
    return (int(f), True) if f.is_integer() and f > 0 else (None, False)


def _clients(db) -> Dict[int, Dict[str, Any]]:
    rows = db.execute(
        f"SELECT id, archived_at, {', '.join(_MODEL_FIELDS)} FROM clients "
        f"WHERE deleted_at IS NULL").fetchall()
    return {r["id"]: dict(r) for r in rows}


def plan(db, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What each row would do. Writes nothing."""
    clients = _clients(db)
    by_name: Dict[str, List[int]] = {}
    for cid, c in clients.items():
        if not c["archived_at"]:
            by_name.setdefault(_norm_name(c["name"]), []).append(cid)

    out, claimed = [], {}
    for i, raw in enumerate(rows):
        raw = raw or {}
        cid, id_ok = _as_id(raw.get("id"))
        name = _cell(raw.get("name"))
        entry: Dict[str, Any] = {"index": i}

        if not id_ok:
            out.append({**entry, "status": "error", "errors": [f"ID '{raw.get('id')}' is not a client ID"]})
            continue
        if cid is not None:
            client = clients.get(cid)
            if client is None:
                out.append({**entry, "status": "not_found", "note": f"No client with ID {cid}"})
                continue
            by = "id"
        elif name:
            hits = by_name.get(_norm_name(name), [])
            if not hits:
                out.append({**entry, "status": "not_found", "note": f"No client named '{name}'"})
                continue
            if len(hits) > 1:
                out.append({**entry, "status": "error", "errors": [
                    f"{len(hits)} clients are named '{name}' — add the ID column to say which one"]})
                continue
            cid, client, by = hits[0], clients[hits[0]], "name"
        else:
            out.append({**entry, "status": "error", "errors": ["The row has neither an ID nor a name"]})
            continue

        entry.update({"client_id": cid, "client_name": client["name"], "matched_by": by})
        if client["archived_at"]:
            out.append({**entry, "status": "error", "errors": [
                f"{client['name']} is archived — restore the client before updating it"]})
            continue
        if cid in claimed:
            out.append({**entry, "status": "error", "errors": [
                f"Row {claimed[cid] + 1} already updates {client['name']}"]})
            continue
        claimed[cid] = i

        changes = []
        keys = FIELDS + (("name",) if by == "id" else ())
        for k in keys:
            new = _cell(raw.get(k))
            if new is None:
                continue
            old = client.get(k)
            if k == "type":
                new = new.lower()
            if (old or "") != new:
                changes.append({"field": k, "label": LABELS[k], "old": old, "new": new})
        if not changes:
            out.append({**entry, "status": "unchanged", "changes": []})
            continue

        merged = {k: client.get(k) for k in _MODEL_FIELDS}
        merged["allow_installments"] = bool(merged.get("allow_installments"))
        merged.update({ch["field"]: ch["new"] for ch in changes})
        try:
            ClientCreate(**merged)
        except ValidationError as e:
            out.append({**entry, "status": "error", "errors": [
                f"{'.'.join(str(x) for x in err.get('loc', []))}: {err.get('msg')}" for err in e.errors()]})
            continue
        out.append({**entry, "status": "update", "changes": changes, "_merged": merged})
    return out


def public(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    keys = ("update", "unchanged", "not_found", "error")
    return {k: sum(1 for r in rows if r["status"] == k) for k in keys}


def apply(db, user, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Apply every 'update' row through the client edit route, one at a time:
    a row that fails is rolled back and reported, and the rest still land."""
    planned = plan(db, rows)
    updated = failed = 0
    for r in planned:
        if r["status"] != "update":
            continue
        try:
            update_client(client_id=r["client_id"], data=ClientCreate(**r["_merged"]), user=user, db=db)
            r["status"] = "updated"
            updated += 1
        except HTTPException as he:
            db.rollback()
            r.update(status="failed", errors=[str(he.detail)])
            failed += 1
        except Exception as e:   # noqa: BLE001 — report the row, keep going
            db.rollback()
            r.update(status="failed", errors=[str(e)])
            failed += 1
    c = counts(planned)
    return {"updated": updated, "unchanged": c["unchanged"], "not_found": c["not_found"],
            "failed": failed + c["error"], "rows": public(planned)}
