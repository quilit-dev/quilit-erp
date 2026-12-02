"""
Bulk import wizard — CSV/Excel onboarding for master data.

Files are parsed on the FRONTEND (the SheetJS `xlsx` lib already bundled for
exports reads both .csv and .xlsx), which keeps the backend free of a new
spreadsheet dependency. The frontend posts already-mapped rows here. Two phases:

    POST /api/imports/{entity}/validate  → dry run, NO writes; per-row preview
    POST /api/imports/{entity}/commit    → inserts valid rows through the SAME
                                           create path the normal UI uses

The commit phase calls the existing `create_*` route functions directly, so no
business logic (validation, audit logging, stock movements, cost layers, …) is
re-implemented or bypassed. Each row commits independently: a row that fails is
rolled back and reported, valid rows are kept.

Supported entities: clients, suppliers, inventory.

Clients also have an UPDATE mode (`mode: "update"`): a sheet of corrections
applied to clients who already exist, matched by ID or name. It never creates
or deletes. See client_import_update.py.
"""
import logging
import re
import sqlite3
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ValidationError

from database import get_db
from permissions import require_auth, check_perm

from routers.clients import ClientCreate, create_client
from routers.suppliers import SupplierCreate, create_supplier
from routers.inventory import InventoryCreate, create_item
from routers.accounting import AccountCreate, create_account
from routers.crm import LeadCreate, create_lead
from routers.hr import EmployeeBody, create_employee
from utils import _now
import client_import_update
import sheet_reader

logger = logging.getLogger("erp.imports")

router = APIRouter()

# A single import call is capped so a stray huge file can't tie up a worker.
MAX_ROWS = 5000

# Inventory import can carry variant data: a "product" column groups rows under
# one product, and these attribute columns become per-SKU attributes. The axis
# subset also builds the variant label ("M / Red").
_INV_AXIS_ATTRS = ["Size", "Color", "Storage", "Model", "Pack Size"]
_INV_ALL_ATTRS  = _INV_AXIS_ATTRS + ["Brand", "Material"]


def _attribute_names(db):
    """(all attribute names, variant-axis names) for this tenant.

    Falls back to the historical constants when attribute_defs is empty or
    absent, so existing imports keep working unchanged.
    """
    try:
        rows = db.execute(
            "SELECT name, is_variant_axis FROM attribute_defs ORDER BY sort_order, name"
        ).fetchall()
    except Exception:
        rows = []
    names = [r["name"] for r in rows if r["name"]]
    if not names:
        return _INV_ALL_ATTRS, set(_INV_AXIS_ATTRS)
    axis = {r["name"] for r in rows if r["name"] and r["is_variant_axis"]}
    return names, axis


def _inventory_post_create(db, user, raw: Dict[str, Any], item_id):
    """After a row's inventory item is created, apply any variant columns:
    link/create the parent product, set the variant label, and record the
    item's attributes. A row with no product/attribute columns is a plain item
    and is left untouched (back-compat)."""
    def col(name):
        for k, v in (raw or {}).items():
            if str(k).strip().lower() == name.lower() and v not in (None, ""):
                return str(v).strip()
        return None

    product_name = col("product")
    # Read the tenant's OWN attribute definitions. The hardcoded list is only a
    # fallback for installs with no attribute system: a customer who defines
    # "Voltage" must be able to import it, and is_variant_axis is the authority
    # on which attributes compose the variant label.
    all_attrs, axis_attrs = _attribute_names(db)
    attrs = [(n, col(n)) for n in all_attrs]
    attrs = [(n, v) for n, v in attrs if v]
    if not product_name and not attrs:
        return

    product_id = None
    if product_name:
        row = db.execute(
            "SELECT id FROM products WHERE name=? AND archived_at IS NULL", (product_name,)
        ).fetchone()
        product_id = row["id"] if row else db.execute(
            "INSERT INTO products (name, product_kind, created_at) VALUES (?, 'variant', ?)",
            (product_name, _now()),
        ).lastrowid

    label_parts = [v for n, v in attrs if n in axis_attrs]
    label = " / ".join(label_parts) if label_parts else None
    db.execute("UPDATE inventory SET product_id=?, variant_label=? WHERE id=?",
               (product_id, label, item_id))
    for n, v in attrs:
        db.execute(
            "INSERT OR IGNORE INTO item_attributes (inventory_id, name, value) VALUES (?,?,?)",
            (item_id, n, v),
        )


# ── Duplicate detectors ──────────────────────────────────────────────────────
# Return the id of an existing (non-archived) record the row would clash with,
# mirroring the uniqueness the normal create endpoints already enforce.
def _dup_supplier(db, m) -> Optional[int]:
    r = db.execute("SELECT id FROM suppliers WHERE name=? AND archived_at IS NULL",
                   (m.name,)).fetchone()
    return r["id"] if r else None


def _dup_inventory(db, m) -> Optional[int]:
    bc = (m.barcode or "").strip()
    if not bc:
        return None
    r = db.execute("SELECT id FROM inventory WHERE barcode=? AND archived_at IS NULL",
                   (bc,)).fetchone()
    return r["id"] if r else None


def _dup_account(db, m) -> Optional[int]:
    code = (m.code or "").strip()
    if not code:
        return None
    r = db.execute("SELECT id FROM chart_of_accounts WHERE code=?", (code,)).fetchone()
    return r["id"] if r else None


# ── Per-entity wizard config ─────────────────────────────────────────────────
# `fields` drives the column-mapping UI; `model` + `create` are the authoritative
# validation + insert path. `dup`/`dup_key` power duplicate skip/flagging.
ENTITIES: Dict[str, dict] = {
    "clients": {
        "module": "clients", "model": ClientCreate, "create": create_client,
        "dup": None, "dup_key": None,
        "fields": [
            {"key": "name",    "label": "Name", "required": True},
            {"key": "company", "label": "Company"},
            {"key": "phone",   "label": "Phone"},
            {"key": "email",   "label": "Email"},
            {"key": "address", "label": "Address"},
            {"key": "type",    "label": "Type", "hint": "private or company"},
            {"key": "notes",   "label": "Notes"},
        ],
    },
    "suppliers": {
        "module": "suppliers", "model": SupplierCreate, "create": create_supplier,
        "dup": _dup_supplier, "dup_key": "name",
        "fields": [
            {"key": "name",               "label": "Name", "required": True},
            {"key": "contact_name",       "label": "Contact name"},
            {"key": "phone",              "label": "Phone"},
            {"key": "email",              "label": "Email"},
            {"key": "payment_terms_days", "label": "Payment terms (days)", "type": "int"},
            {"key": "notes",              "label": "Notes"},
        ],
    },
    "inventory": {
        "module": "inventory", "model": InventoryCreate, "create": create_item,
        "dup": _dup_inventory, "dup_key": "barcode", "post_create": _inventory_post_create,
        "fields": [
            {"key": "name",            "label": "Name", "required": True},
            {"key": "category",        "label": "Category"},
            {"key": "product_type",    "label": "Product type",
             "hint": "raw_material / semi_finished / finished / consumable"},
            {"key": "quantity",        "label": "Quantity", "type": "number"},
            {"key": "min_stock",       "label": "Min stock", "type": "number"},
            {"key": "unit_cost",       "label": "Unit cost", "type": "number"},
            {"key": "sale_price",      "label": "Sale price", "type": "number"},
            {"key": "supplier",        "label": "Supplier"},
            {"key": "unit",            "label": "Unit"},
            {"key": "barcode",         "label": "Barcode"},
            {"key": "lot_tracked",     "label": "Lot tracked", "type": "bool"},
            {"key": "shelf_life_days", "label": "Shelf life (days)", "type": "int"},
            {"key": "price_currency",  "label": "Price currency",
             "hint": "USD or the secondary currency; blank = USD"},
            # Variant columns (optional): same-named "product" rows group into one
            # product; the attribute columns build the variant + its attributes.
            {"key": "product",         "label": "Product (groups variants)"},
            # Attribute columns are appended per tenant from attribute_defs -
            # see _with_dynamic_attributes. They used to be a hardcoded six
            # (Size/Color/Storage/Model/Brand/Material), which meant a customer
            # who defined "Voltage" could configure it in the UI and then had no
            # way to import it.
        ],
    },
    "accounts": {
        "module": "accounting", "model": AccountCreate, "create": create_account,
        "dup": _dup_account, "dup_key": "code",
        "fields": [
            {"key": "code",           "label": "Code", "required": True},
            {"key": "name",           "label": "Name", "required": True},
            {"key": "type",           "label": "Type", "required": True,
             "hint": "Asset / Liability / Equity / Income / Expense"},
            {"key": "subtype",        "label": "Group"},
            {"key": "normal_balance", "label": "Normal balance", "hint": "debit or credit (optional)"},
            {"key": "description",    "label": "Description"},
        ],
    },
    "leads": {
        "module": "crm", "model": LeadCreate, "create": create_lead,
        "dup": None, "dup_key": None,
        "fields": [
            {"key": "name",            "label": "Name", "required": True},
            {"key": "company",         "label": "Company"},
            {"key": "email",           "label": "Email"},
            {"key": "phone",           "label": "Phone"},
            {"key": "source",          "label": "Source", "hint": "web / referral / cold_call / social / other"},
            {"key": "status",          "label": "Status", "hint": "New / Contacted / Qualified / Proposal / Negotiation / Won / Lost"},
            {"key": "score",           "label": "Score", "type": "int"},
            {"key": "estimated_value", "label": "Estimated value", "type": "number"},
            {"key": "expected_close",  "label": "Expected close", "hint": "YYYY-MM-DD"},
            {"key": "notes",           "label": "Notes"},
        ],
    },
    "employees": {
        "module": "hr", "model": EmployeeBody, "create": create_employee,
        "dup": None, "dup_key": None,
        "fields": [
            {"key": "full_name",       "label": "Full name", "required": True},
            {"key": "job_title",       "label": "Job title"},
            {"key": "employment_type", "label": "Employment type", "hint": "Full-time / Part-time / Contract"},
            {"key": "status",          "label": "Status", "hint": "Active / On leave / Terminated"},
            {"key": "hire_date",       "label": "Hire date", "hint": "YYYY-MM-DD"},
            {"key": "end_date",        "label": "End date", "hint": "YYYY-MM-DD"},
            {"key": "email",           "label": "Email"},
            {"key": "phone",           "label": "Phone"},
            {"key": "salary",          "label": "Salary", "type": "number"},
            {"key": "address",         "label": "Address"},
            {"key": "notes",           "label": "Notes"},
        ],
    },
}


class ImportPayload(BaseModel):
    rows: List[Dict[str, Any]]
    on_duplicate: Optional[str] = "skip"   # "skip" | "error"
    # "create" adds new records (the default); "update" changes existing
    # clients and never adds one. Only clients support "update".
    mode: Optional[str] = "create"


def _entity_or_404(entity: str) -> dict:
    cfg = ENTITIES.get(entity)
    if not cfg:
        raise HTTPException(404, f"Unknown import type '{entity}'.")
    return cfg


# A number followed by its unit — "30 days", "5 kg", "12 pcs." A spreadsheet
# column headed "Payment Terms" reads better with the unit in the cell, and
# people type it that way, so the importer understands it rather than rejecting
# the row. Anything with digits after the unit ("30-60") does NOT match and is
# left for the model to reject: it means something we cannot safely guess at.
_NUM_WITH_UNIT = re.compile(r"^(?P<num>-?[\d.,]+)\s*[A-Za-z%]+\.?$")
_THOUSANDS = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")

_BOOLS = {"yes": True, "y": True, "true": True, "1": True, "on": True,
          "no": False, "n": False, "false": False, "0": False, "off": False}


def _coerce(value: Any, kind: str) -> Any:
    """Best-effort typed value for a spreadsheet cell.

    Returns the value UNCHANGED when it cannot help, so the model still produces
    the error the user reads. Guessing further would turn a bad cell into a
    plausible wrong number, which is worse than a rejected row.

    This exists because the field types declared in ENTITIES were previously
    documentation only: every cell went to Pydantic as a raw string, so our own
    suppliers export — which wrote "30 days" — could not be imported back.
    """
    if not isinstance(value, str) or not kind:
        return value                      # xlsx numerics arrive already typed
    s = value.strip()
    if not s:
        return None

    if kind == "bool":
        return _BOOLS.get(s.lower(), value)

    if kind in ("int", "number"):
        m = _NUM_WITH_UNIT.match(s)
        if m:
            s = m.group("num")
        if _THOUSANDS.match(s):
            s = s.replace(",", "")
        try:
            f = float(s)
        except ValueError:
            return value                  # not a number at all — let it fail
        if kind == "number":
            return f
        # "30.0" is 30; "30.5" is not an integer and must not be silently
        # truncated into one.
        return int(f) if f.is_integer() else value

    return value


def _clean(raw: Dict[str, Any], fields: list) -> Dict[str, Any]:
    """Drop unknown keys, strip strings, turn blanks into None so optional
    columns left empty fall back to their model defaults, and coerce each cell
    to the type its field declares."""
    kinds = {f["key"]: f.get("type") for f in fields}
    out: Dict[str, Any] = {}
    for k, v in (raw or {}).items():
        if k not in kinds:
            continue
        if isinstance(v, str):
            v = v.strip()
        # A blank cell is OMITTED, not sent as None. `Optional[int] = 30` accepts
        # an explicit None as a value, so passing it stored NULL and skipped the
        # default the field declares — a supplier imported with an empty terms
        # column got no terms rather than 30. Import only ever creates, so there
        # is no value here to deliberately clear.
        if v is None or v == "":
            continue
        out[k] = _coerce(v, kinds[k])
    return out


def _parse_row(cfg: dict, raw: Dict[str, Any]):
    """(model, errors) — Pydantic validates exactly as the live endpoint does."""
    try:
        return cfg["model"](**_clean(raw, cfg["fields"])), []
    except ValidationError as e:
        errs = []
        for err in e.errors():
            loc = ".".join(str(x) for x in err.get("loc", [])) or "row"
            errs.append(f"{loc}: {err.get('msg')}")
        return None, errs


def _dup_value(cfg: dict, model) -> Optional[str]:
    key = cfg.get("dup_key")
    if not key:
        return None
    v = getattr(model, key, None)
    if isinstance(v, str):
        v = v.strip().lower()
    return v or None


def _guard(entity: str, payload: ImportPayload, user, db, action="create") -> dict:
    cfg = _entity_or_404(entity)
    check_perm(user, db, cfg["module"], action)
    if len(payload.rows) > MAX_ROWS:
        raise HTTPException(400, f"Too many rows ({len(payload.rows)}). "
                                 f"Limit is {MAX_ROWS} per import.")
    return cfg


def _with_dynamic_attributes(entity: str, cfg: dict, db) -> dict:
    """Append this tenant's OWN attribute names as importable columns.

    Attributes are user-defined (attribute_defs), so the importable column set
    cannot be a constant: it has to be read per tenant, or the wizard offers
    columns nobody uses and hides the ones they do.
    """
    if entity != "inventory":
        return cfg
    try:
        # GROUP BY, not SELECT DISTINCT ... ORDER BY sort_order. Postgres rejects
        # ordering a DISTINCT by a column that is not selected ("ORDER BY
        # expressions must appear in select list"), while SQLite allows it — so
        # this ran clean in tests and every dev install and failed only on the
        # deployed database, where the except below turned it into silence.
        rows = db.execute(
            "SELECT name, MIN(sort_order) AS first_order FROM attribute_defs "
            "GROUP BY name ORDER BY first_order, name"
        ).fetchall()
    except Exception:
        # An install with no attribute system has no such table, which is the
        # expected case. Logged rather than passed over silently: this same
        # branch swallowed the SQL error above, so the wizard quietly offered
        # none of the tenant's own columns instead of reporting a fault.
        logger.warning("attribute_defs unreadable; importing without the "
                       "tenant's own attribute columns", exc_info=True)
        return cfg
    known = {f["key"] for f in cfg["fields"]}
    extra = [{"key": r["name"], "label": r["name"], "attribute": True}
             for r in rows if r["name"] and r["name"] not in known]
    if not extra:
        return cfg
    merged = dict(cfg)
    merged["fields"] = cfg["fields"] + extra
    return merged


UPDATABLE = {"clients"}


def _update_mode(entity: str, mode: Optional[str]) -> bool:
    if (mode or "create") == "create":
        return False
    if mode != "update" or entity not in UPDATABLE:
        raise HTTPException(400, f"'{mode}' is not an import mode for {entity}.")
    return True


@router.get("/{entity}/schema")
def import_schema(entity: str, mode: Optional[str] = None, user=Depends(require_auth),
                  db: sqlite3.Connection = Depends(get_db)):
    cfg = _entity_or_404(entity)
    if _update_mode(entity, mode):
        check_perm(user, db, cfg["module"], "edit")
        return {"entity": entity, "mode": "update", "fields": client_import_update.SCHEMA}
    check_perm(user, db, cfg["module"], "create")
    cfg = _with_dynamic_attributes(entity, cfg, db)
    return {"entity": entity, "fields": cfg["fields"]}


@router.post("/{entity}/parse")
async def import_parse(entity: str, file: UploadFile = File(...), user=Depends(require_auth),
                       db: sqlite3.Connection = Depends(get_db)):
    """Read an uploaded .xlsx / .csv into a header row and data rows.

    For the phone app, which has no spreadsheet library: the web wizard reads
    the file in the browser and never calls this. Nothing is written; the rows
    still go through /validate and /commit like any other import."""
    cfg = _entity_or_404(entity)
    if not (_can(user, db, cfg["module"], "create") or _can(user, db, cfg["module"], "edit")):
        raise HTTPException(403, "You do not have permission to import here.")
    data = await file.read(sheet_reader.MAX_UPLOAD + 1)
    try:
        headers, rows = sheet_reader.read(file.filename or "", data)
    except sheet_reader.SheetError as e:
        raise HTTPException(400, str(e))
    return {"headers": headers, "rows": rows}


def _can(user, db, module, action) -> bool:
    try:
        check_perm(user, db, module, action)
        return True
    except HTTPException:
        return False


@router.post("/{entity}/validate")
def import_validate(entity: str, payload: ImportPayload, user=Depends(require_auth),
                    db: sqlite3.Connection = Depends(get_db)):
    """Dry run: parse + duplicate-check every row. Read-only — no writes."""
    if _update_mode(entity, payload.mode):
        _guard(entity, payload, user, db, action="edit")
        planned = client_import_update.plan(db, payload.rows)
        return {"entity": entity, "mode": "update", "total": len(payload.rows),
                **client_import_update.counts(planned),
                "rows": client_import_update.public(planned)}
    cfg = _guard(entity, payload, user, db)
    rows, ok, dup, bad = [], 0, 0, 0
    seen: Dict[str, int] = {}
    for i, raw in enumerate(payload.rows):
        model, errs = _parse_row(cfg, raw)
        if errs:
            bad += 1
            rows.append({"index": i, "status": "error", "errors": errs})
            continue
        status, note = "ok", None
        kv = _dup_value(cfg, model)
        if kv is not None:
            if kv in seen:
                status, note = "duplicate", f"duplicate {cfg['dup_key']} in file (row {seen[kv] + 1})"
            elif cfg["dup"] and cfg["dup"](db, model):
                status, note = "duplicate", f"{cfg['dup_key']} already exists"
            seen.setdefault(kv, i)
        ok += status == "ok"
        dup += status == "duplicate"
        rows.append({"index": i, "status": status, "note": note,
                     "preview": model.model_dump()})
    return {"entity": entity, "total": len(payload.rows),
            "ok": ok, "duplicates": dup, "errors": bad, "rows": rows}


@router.post("/{entity}/commit")
def import_commit(entity: str, payload: ImportPayload, user=Depends(require_auth),
                  db: sqlite3.Connection = Depends(get_db)):
    """Insert valid rows via the real create path. Each row is independent: a
    failed row is rolled back and reported; valid rows are committed."""
    if _update_mode(entity, payload.mode):
        _guard(entity, payload, user, db, action="edit")
        res = client_import_update.apply(db, user, payload.rows)
        from audit_log import log_action
        log_action(db, user, "import", entity, None, f"Bulk update — {entity}",
                   {k: res[k] for k in ("updated", "unchanged", "not_found", "failed")})
        db.commit()
        return {"entity": entity, "mode": "update", **res}
    cfg = _guard(entity, payload, user, db)
    created = skipped = failed = 0
    details, seen = [], {}
    for i, raw in enumerate(payload.rows):
        model, errs = _parse_row(cfg, raw)
        if errs:
            failed += 1
            details.append({"index": i, "status": "failed", "errors": errs})
            continue
        kv = _dup_value(cfg, model)
        is_dup = kv is not None and (kv in seen or (cfg["dup"] and cfg["dup"](db, model)))
        if kv is not None:
            seen.setdefault(kv, i)
        if is_dup:
            if payload.on_duplicate == "error":
                failed += 1
                details.append({"index": i, "status": "failed",
                                "errors": [f"duplicate {cfg['dup_key']}"]})
            else:
                skipped += 1
                details.append({"index": i, "status": "skipped", "note": "duplicate"})
            continue
        try:
            res = cfg["create"](data=model, user=user, db=db)
            post = cfg.get("post_create")
            if post:
                # Apply variant/attribute columns, then commit so a later row's
                # rollback can't undo this row's (already-created) item.
                post(db, user, raw, res.get("id"))
                db.commit()
            created += 1
            details.append({"index": i, "status": "created", "id": res.get("id")})
        except HTTPException as he:
            db.rollback()
            failed += 1
            details.append({"index": i, "status": "failed", "errors": [str(he.detail)]})
        except Exception as e:   # noqa: BLE001 — surface any row error, keep going
            db.rollback()
            failed += 1
            details.append({"index": i, "status": "failed", "errors": [str(e)]})
    from audit_log import log_action
    log_action(db, user, "import", entity, None, f"Bulk import — {entity}",
               {"created": created, "skipped": skipped, "failed": failed})
    db.commit()
    return {"entity": entity, "created": created, "skipped": skipped,
            "failed": failed, "rows": details}
