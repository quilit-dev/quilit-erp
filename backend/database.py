import sqlite3, os, threading, logging
from datetime import datetime
from contextlib import contextmanager

from db_compat import CompatConn
from dialect import get_dialect
from tenant_context import (IS_SCHEMA_TENANCY, current_schema, valid_schema_name,
                            DEFAULT_SCHEMA)

DB_PATH = os.environ.get("DB_PATH", "erp.db")

# Database backend selector for the SaaS migration (docs/SAAS_ARCHITECTURE.md §5).
#   'sqlite'   — default. Desktop / self-hosted / tests. The CompatConn wrapper is
#                transparent here (identity dialect; native sqlite3.Row passes
#                through), so behavior is byte-for-byte what it was before.
#   'postgres' — cloud backend. Wired in Phase 1.
DB_BACKEND = os.environ.get("DB_BACKEND", "sqlite").lower()

def _configure(conn):
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -8000")
    return conn

_PG_POOL = None
_PG_POOL_LOCK = threading.Lock()


def _pg_pool():
    """The process-wide PostgreSQL connection pool, created on first use.

    Every request used to open its own connection and close it again. On a
    private network that handshake measured ~33 ms against ~0.05 ms for a
    simple query — so the connection, not the work, dominated a request. It
    also meant in-flight requests each held a backend process, and gunicorn
    workers x threadpool threads can exceed `max_connections`, which fails
    every request at once rather than merely slowing them down.

    Sizing: max_size is PER WORKER PROCESS. The ceiling is
    `WEB_CONCURRENCY x DB_POOL_MAX` connections, which must stay under the
    server's `max_connections` with room for migrations, psql and backups.
    """
    global _PG_POOL
    if _PG_POOL is None:
        with _PG_POOL_LOCK:
            if _PG_POOL is None:
                from psycopg_pool import ConnectionPool
                from psycopg.rows import dict_row
                _PG_POOL = ConnectionPool(
                    _pg_dsn(),
                    min_size=int(os.environ.get("DB_POOL_MIN", "1")),
                    max_size=int(os.environ.get("DB_POOL_MAX", "10")),
                    # Wait rather than fail when every connection is busy; a
                    # brief queue is far better than a 500 under a burst.
                    timeout=float(os.environ.get("DB_POOL_TIMEOUT", "15")),
                    kwargs={
                        "row_factory": dict_row,
                        # NO server-side prepared statements. psycopg auto-
                        # prepares a query after a few executions, and a
                        # prepared plan resolves table names ONCE, against the
                        # search_path in force at prepare time. On a pooled
                        # connection that later serves another tenant, the
                        # cached plan would still read the first tenant's
                        # tables — a silent cross-tenant data leak that no
                        # amount of SET search_path would correct.
                        "prepare_threshold": None,
                    },
                    open=True,
                )
                _warn_if_pool_can_exhaust_connections(_PG_POOL)
    return _PG_POOL


def _warn_if_pool_can_exhaust_connections(pool):
    """Shout at boot if WEB_CONCURRENCY x DB_POOL_MAX can outrun the server.

    Exceeding `max_connections` does not degrade gracefully — every worker
    starts failing with "too many clients already" at the same moment, and it
    happens under load, which is exactly when nobody wants to be reading
    tuning documentation. Cheap to check once; the numbers are static.
    """
    try:
        workers = int(os.environ.get("WEB_CONCURRENCY", "3"))
        demand = workers * pool.max_size
        with pool.connection() as raw:
            with raw.cursor() as cur:
                cur.execute("SHOW max_connections")
                row = cur.fetchone()
                limit = int(row["max_connections"] if isinstance(row, dict)
                            else row[0])
        # Reserve a slice for psql, migrations, backups and the platform itself.
        if demand > limit * 0.8:
            print(
                f"WARNING: this app may open up to {demand} PostgreSQL "
                f"connections ({workers} workers x pool max {pool.max_size}) "
                f"against max_connections={limit}. Lower DB_POOL_MAX or "
                f"WEB_CONCURRENCY, or raise max_connections.",
                flush=True,
            )
    except Exception:
        pass          # never let a diagnostic stop the app from starting


def close_pg_pool():
    """Release pooled connections (tests, shutdown hooks)."""
    global _PG_POOL
    if _PG_POOL is not None:
        try:
            _PG_POOL.close()
        finally:
            _PG_POOL = None


def get_db():
    """Yield a request-scoped DB connection wrapped in CompatConn.

    The wrapper lets the routers' raw SQL run unchanged on whichever backend
    DB_BACKEND selects. In 'sqlite' mode the wrapping is transparent; the
    PostgreSQL branch (pooling + per-tenant search_path) is added in Phase 1.
    """
    if DB_BACKEND in ("sqlite", "sqlite3"):
        raw = _configure(sqlite3.connect(DB_PATH, check_same_thread=False))
        conn = CompatConn(raw, get_dialect("sqlite"))
        try:
            yield conn
        finally:
            conn.close()
    elif DB_BACKEND in ("postgres", "postgresql", "pg"):
        pool = _pg_pool()
        with pool.connection() as raw:
            # search_path is applied on EVERY checkout, not at connect time.
            #
            # It used to ride on the connect options, which was safe only
            # because every request opened its own connection. Pooled
            # connections are reused, so a connection last used by one tenant
            # would otherwise serve the next request still pointing at the
            # previous tenant's schema. This SET is the entire isolation
            # guarantee — never make it conditional.
            schema = current_schema() if IS_SCHEMA_TENANCY else DEFAULT_SCHEMA
            if not valid_schema_name(schema):
                schema = DEFAULT_SCHEMA
            with raw.cursor() as cur:
                cur.execute(f'SET search_path TO "{schema}", public')

            conn = CompatConn(raw, get_dialect("postgres"))
            try:
                yield conn
            finally:
                # Discard any uncommitted work (mirrors closing a sqlite
                # connection); routers persist via explicit db.commit().
                # Done HERE rather than left to the pool, whose context manager
                # COMMITS on a clean exit — which would silently persist work a
                # router deliberately did not commit.
                try:
                    raw.rollback()
                except Exception:
                    pass
    else:
        raise RuntimeError(f"Unknown DB_BACKEND={DB_BACKEND!r}")


@contextmanager
def session():
    """A tenant-scoped DB connection for use OUTSIDE a request — background jobs,
    the worker, CLI scripts. Mirrors request-time ``Depends(get_db)`` exactly (same
    backend, same per-tenant search_path, same discard-on-exit cleanup), so the
    same raw SQL works. Persist with an explicit ``db.commit()``. Usage:

        with database.session() as db:
            db.execute(...)
            db.commit()
    """
    gen = get_db()
    db = next(gen)
    try:
        yield db
    finally:
        gen.close()


# ── Migration helpers ─────────────────────────────────────────────────────────

def _run_migrations(conn, c):
    """Apply and record schema migrations. Each is idempotent and recorded once."""
    c.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT UNIQUE NOT NULL,
            applied_at TEXT NOT NULL
        )
    """)
    conn.commit()

    applied = {row[0] for row in c.execute("SELECT name FROM schema_migrations").fetchall()}

    def done(name):
        c.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, datetime('now'))",
            (name,)
        )

    def need(name):
        return name not in applied

    def cols(table):
        # pragma_table_info() is a table-valued function and accepts a bound
        # parameter, so the table name is never interpolated into SQL text.
        return [r[0] for r in c.execute(
            "SELECT name FROM pragma_table_info(?)", (table,)
        ).fetchall()]

    def all_tables():
        return [r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]

    def add_col(name, table, col, sql):
        if not need(name):
            return
        if table in all_tables() and col not in cols(table):
            c.execute(sql)
        done(name)

    # ── 001: soft-delete columns ─────────────────────────────────────────
    # Each ALTER is a fixed literal statement — ALTER TABLE cannot bind an
    # identifier as a parameter, so the table name is hard-coded, not built.
    if need("001_soft_delete"):
        tbls = all_tables()
        _soft_delete_alters = {
            "clients":    "ALTER TABLE clients ADD COLUMN deleted_at TEXT DEFAULT NULL",
            "projects":   "ALTER TABLE projects ADD COLUMN deleted_at TEXT DEFAULT NULL",
            "quotations": "ALTER TABLE quotations ADD COLUMN deleted_at TEXT DEFAULT NULL",
            "invoices":   "ALTER TABLE invoices ADD COLUMN deleted_at TEXT DEFAULT NULL",
            "inventory":  "ALTER TABLE inventory ADD COLUMN deleted_at TEXT DEFAULT NULL",
            "purchases":  "ALTER TABLE purchases ADD COLUMN deleted_at TEXT DEFAULT NULL",
            "expenses":   "ALTER TABLE expenses ADD COLUMN deleted_at TEXT DEFAULT NULL",
        }
        for tbl, alter_sql in _soft_delete_alters.items():
            if tbl in tbls and "deleted_at" not in cols(tbl):
                c.execute(alter_sql)
        done("001_soft_delete")

    # ── 002: migrate paid_amount column → invoice_payments rows ──────────
    if need("002_invoice_paid_amount"):
        if "invoices" in all_tables() and "paid_amount" in cols("invoices"):
            old_invoices = c.execute(
                "SELECT id, paid_amount FROM invoices WHERE paid_amount > 0"
            ).fetchall()
            for inv in old_invoices:
                existing = c.execute(
                    "SELECT COUNT(*) FROM invoice_payments WHERE invoice_id=?", (inv[0],)
                ).fetchone()[0]
                if existing == 0:
                    c.execute(
                        "INSERT INTO invoice_payments (invoice_id, amount, method, note, paid_at) "
                        "VALUES (?,?,'Cash','Migrated from paid_amount',datetime('now'))",
                        (inv[0], inv[1])
                    )
            c.executescript("""
                CREATE TABLE IF NOT EXISTS invoices_new (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_number TEXT UNIQUE NOT NULL,
                    quotation_id   INTEGER REFERENCES quotations(id),
                    project_id     INTEGER REFERENCES projects(id),
                    client_id      INTEGER REFERENCES clients(id),
                    amount         REAL DEFAULT 0,
                    due_date       TEXT,
                    notes          TEXT,
                    created_at     TEXT
                );
                INSERT OR IGNORE INTO invoices_new
                    (id, invoice_number, quotation_id, project_id, client_id, amount, due_date, notes, created_at)
                SELECT id, invoice_number, NULL, project_id, client_id, amount, due_date, notes, created_at
                FROM invoices;
                DROP TABLE invoices;
                ALTER TABLE invoices_new RENAME TO invoices;
            """)
        done("002_invoice_paid_amount")

    # ── 003: drop legacy quotation_payments table ─────────────────────────
    if need("003_drop_quotation_payments"):
        if "quotation_payments" in all_tables():
            c.execute("DROP TABLE quotation_payments")
        done("003_drop_quotation_payments")

    # ── 004–006: quotation and project columns ────────────────────────────
    add_col("004_quotation_project_name", "quotations", "project_name",
            "ALTER TABLE quotations ADD COLUMN project_name TEXT DEFAULT NULL")
    add_col("005_project_expected_revenue", "projects", "expected_revenue",
            "ALTER TABLE projects ADD COLUMN expected_revenue REAL DEFAULT 0")
    add_col("006_project_source_quotation", "projects", "source_quotation_id",
            "ALTER TABLE projects ADD COLUMN source_quotation_id INTEGER REFERENCES quotations(id)")

    # ── 007: rename inventory.unit_price → unit_cost ──────────────────────
    if need("007_inventory_unit_cost"):
        if "inventory" in all_tables():
            inv_cols = cols("inventory")
            if "unit_price" in inv_cols and "unit_cost" not in inv_cols:
                c.executescript("""
                    CREATE TABLE IF NOT EXISTS inventory_new (
                        id         INTEGER PRIMARY KEY AUTOINCREMENT,
                        name       TEXT NOT NULL,
                        category   TEXT,
                        quantity   REAL DEFAULT 0,
                        min_stock  REAL DEFAULT 0,
                        unit_cost  REAL DEFAULT 0,
                        supplier   TEXT,
                        unit       TEXT DEFAULT 'pcs',
                        created_at TEXT,
                        deleted_at TEXT DEFAULT NULL
                    );
                    INSERT INTO inventory_new
                        (id, name, category, quantity, min_stock, unit_cost, supplier, unit, created_at, deleted_at)
                    SELECT id, name, category, quantity, min_stock, unit_price, supplier, unit, created_at,
                           CASE WHEN typeof(deleted_at)='null' THEN NULL ELSE deleted_at END
                    FROM inventory;
                    DROP TABLE inventory;
                    ALTER TABLE inventory_new RENAME TO inventory;
                """)
        done("007_inventory_unit_cost")

    # ── 008: purchases supplier_id FK ────────────────────────────────────
    add_col("008_purchases_supplier_id", "purchases", "supplier_id",
            "ALTER TABLE purchases ADD COLUMN supplier_id INTEGER REFERENCES suppliers(id)")

    # ── 009–011: invoice financial-safety columns ─────────────────────────
    add_col("009_invoice_version",     "invoices", "version",
            "ALTER TABLE invoices ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    add_col("010_invoice_voided_at",   "invoices", "voided_at",
            "ALTER TABLE invoices ADD COLUMN voided_at TEXT DEFAULT NULL")
    add_col("011_invoice_void_reason", "invoices", "void_reason",
            "ALTER TABLE invoices ADD COLUMN void_reason TEXT DEFAULT NULL")

    # ── 012: payment idempotency key ──────────────────────────────────────
    add_col("012_payment_idempotency", "invoice_payments", "idempotency_key",
            "ALTER TABLE invoice_payments ADD COLUMN idempotency_key TEXT DEFAULT NULL")

    # ── 013–019: users table columns ─────────────────────────────────────
    add_col("013_users_email",          "users", "email",
            "ALTER TABLE users ADD COLUMN email TEXT")
    add_col("014_users_is_active",      "users", "is_active",
            "ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1")
    add_col("015_users_is_superadmin",  "users", "is_superadmin",
            "ALTER TABLE users ADD COLUMN is_superadmin INTEGER DEFAULT 0")
    add_col("016_users_role_id",        "users", "role_id",
            "ALTER TABLE users ADD COLUMN role_id INTEGER REFERENCES roles(id)")
    add_col("017_users_last_login",     "users", "last_login",
            "ALTER TABLE users ADD COLUMN last_login TEXT")
    add_col("018_users_deleted_at",     "users", "deleted_at",
            "ALTER TABLE users ADD COLUMN deleted_at TEXT")
    add_col("019_users_must_change_pw", "users", "must_change_password",
            "ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")

    # ── 020–021: expense void columns ────────────────────────────────────
    add_col("020_expenses_voided_at",   "expenses", "voided_at",
            "ALTER TABLE expenses ADD COLUMN voided_at TEXT DEFAULT NULL")
    add_col("021_expenses_void_reason", "expenses", "void_reason",
            "ALTER TABLE expenses ADD COLUMN void_reason TEXT DEFAULT NULL")

    # ── 022: archived_at + archive_reason for all entity tables ──────────
    # Fixed literal ALTER statements per table — see the note on migration 001.
    if need("022_archive_columns"):
        _archive_col_alters = {
            "clients":    ("ALTER TABLE clients ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE clients ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "projects":   ("ALTER TABLE projects ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE projects ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "quotations": ("ALTER TABLE quotations ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE quotations ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "invoices":   ("ALTER TABLE invoices ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE invoices ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "inventory":  ("ALTER TABLE inventory ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE inventory ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "purchases":  ("ALTER TABLE purchases ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE purchases ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "expenses":   ("ALTER TABLE expenses ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE expenses ADD COLUMN archive_reason TEXT DEFAULT NULL"),
            "suppliers":  ("ALTER TABLE suppliers ADD COLUMN archived_at TEXT DEFAULT NULL",
                           "ALTER TABLE suppliers ADD COLUMN archive_reason TEXT DEFAULT NULL"),
        }
        tbls = all_tables()
        for tbl, (archived_at_sql, archive_reason_sql) in _archive_col_alters.items():
            if tbl in tbls:
                if "archived_at" not in cols(tbl):
                    c.execute(archived_at_sql)
                if "archive_reason" not in cols(tbl):
                    c.execute(archive_reason_sql)
        done("022_archive_columns")

    # ── 023: documents table for PDF/HTML attachments ─────────────────────
    if need("023_documents"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                record_type  TEXT NOT NULL,
                record_id    INTEGER NOT NULL,
                client_id    INTEGER,
                project_id   INTEGER,
                title        TEXT NOT NULL,
                html_content TEXT NOT NULL,
                created_at   TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_documents_record  ON documents(record_type, record_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_documents_client  ON documents(client_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_documents_project ON documents(project_id)")
        done("023_documents")

    # ── 024: CRM leads ────────────────────────────────────────────────────
    if need("024_crm_leads"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS crm_leads (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL,
                company         TEXT,
                email           TEXT,
                phone           TEXT,
                source          TEXT DEFAULT 'Other',
                status          TEXT DEFAULT 'New',
                score           INTEGER DEFAULT 0,
                estimated_value REAL DEFAULT 0,
                expected_close  TEXT,
                assigned_to     INTEGER REFERENCES users(id),
                client_id       INTEGER REFERENCES clients(id),
                notes           TEXT,
                archived_at     TEXT DEFAULT NULL,
                created_at      TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_leads_status    ON crm_leads(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_leads_client_id ON crm_leads(client_id)")
        done("024_crm_leads")

    # ── 025: CRM contacts ─────────────────────────────────────────────────
    if need("025_crm_contacts"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS crm_contacts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id   INTEGER REFERENCES clients(id),
                lead_id     INTEGER REFERENCES crm_leads(id),
                name        TEXT NOT NULL,
                title       TEXT,
                email       TEXT,
                phone       TEXT,
                is_primary  INTEGER DEFAULT 0,
                notes       TEXT,
                archived_at TEXT DEFAULT NULL,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_contacts_client ON crm_contacts(client_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_contacts_lead   ON crm_contacts(lead_id)")
        done("025_crm_contacts")

    # ── 026: CRM activities ───────────────────────────────────────────────
    if need("026_crm_activities"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS crm_activities (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                type        TEXT NOT NULL,
                subject     TEXT NOT NULL,
                description TEXT,
                client_id   INTEGER REFERENCES clients(id),
                lead_id     INTEGER REFERENCES crm_leads(id),
                contact_id  INTEGER REFERENCES crm_contacts(id),
                user_id     INTEGER REFERENCES users(id),
                due_date    TEXT,
                done_at     TEXT,
                outcome     TEXT,
                archived_at TEXT DEFAULT NULL,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_activities_client   ON crm_activities(client_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_activities_lead     ON crm_activities(lead_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_activities_due_date ON crm_activities(due_date)")
        done("026_crm_activities")

    # ── 027: CRM deals ────────────────────────────────────────────────────
    if need("027_crm_deals"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS crm_deals (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                title          TEXT NOT NULL,
                client_id      INTEGER REFERENCES clients(id),
                lead_id        INTEGER REFERENCES crm_leads(id),
                quotation_id   INTEGER REFERENCES quotations(id),
                stage          TEXT DEFAULT 'Prospect',
                value          REAL DEFAULT 0,
                probability    INTEGER DEFAULT 0,
                expected_close TEXT,
                won_at         TEXT,
                lost_at        TEXT,
                lost_reason    TEXT,
                assigned_to    INTEGER REFERENCES users(id),
                notes          TEXT,
                archived_at    TEXT DEFAULT NULL,
                created_at     TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_deals_client_id ON crm_deals(client_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_deals_stage     ON crm_deals(stage)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_crm_deals_lead_id   ON crm_deals(lead_id)")
        done("027_crm_deals")

    if need("028_planning_projects"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS planning_projects (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                name         TEXT NOT NULL,
                description  TEXT,
                client_id    INTEGER REFERENCES clients(id),
                color        TEXT DEFAULT '#4f8ef7',
                start_date   TEXT,
                end_date     TEXT,
                status       TEXT DEFAULT 'Active',
                created_by   INTEGER REFERENCES users(id),
                archived_at  TEXT DEFAULT NULL,
                created_at   TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_planning_projects_client ON planning_projects(client_id)")
        done("028_planning_projects")

    if need("029_planning_tasks"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS planning_tasks (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id     INTEGER NOT NULL REFERENCES planning_projects(id) ON DELETE CASCADE,
                name           TEXT NOT NULL,
                description    TEXT,
                assigned_to    INTEGER REFERENCES users(id),
                status         TEXT DEFAULT 'To Do',
                priority       TEXT DEFAULT 'Medium',
                start_date     TEXT,
                end_date       TEXT,
                progress       INTEGER DEFAULT 0,
                milestone_id   INTEGER REFERENCES planning_milestones(id),
                depends_on     INTEGER REFERENCES planning_tasks(id),
                color          TEXT,
                sort_order     INTEGER DEFAULT 0,
                archived_at    TEXT DEFAULT NULL,
                created_at     TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_planning_tasks_project ON planning_tasks(project_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_planning_tasks_assigned ON planning_tasks(assigned_to)")
        done("029_planning_tasks")

    if need("030_planning_milestones"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS planning_milestones (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id  INTEGER NOT NULL REFERENCES planning_projects(id) ON DELETE CASCADE,
                name        TEXT NOT NULL,
                due_date    TEXT,
                reached_at  TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_planning_milestones_project ON planning_milestones(project_id)")
        done("030_planning_milestones")

    if need("031_notifications"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER REFERENCES users(id) ON DELETE CASCADE,
                type        TEXT NOT NULL,
                title       TEXT NOT NULL,
                body        TEXT,
                link        TEXT,
                entity_type TEXT,
                entity_id   INTEGER,
                is_read     INTEGER NOT NULL DEFAULT 0,
                read_at     TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_notifications_user    ON notifications(user_id, is_read)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_notifications_type    ON notifications(type)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications(created_at)")
        done("031_notifications")

    # ── 032: approval policies ────────────────────────────────────────────
    if need("032_approval_policies"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS approval_policies (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL,
                description     TEXT,
                module          TEXT NOT NULL,
                trigger_action  TEXT NOT NULL DEFAULT 'create',
                condition_logic TEXT NOT NULL DEFAULT 'AND',
                conditions      TEXT NOT NULL DEFAULT '[]',
                approval_type   TEXT NOT NULL DEFAULT 'single',
                approver_roles  TEXT NOT NULL DEFAULT '[]',
                steps           TEXT NOT NULL DEFAULT '[]',
                priority        INTEGER NOT NULL DEFAULT 0,
                is_active       INTEGER NOT NULL DEFAULT 1,
                created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            )
        """)
        done("032_approval_policies")

    # ── 033: approval requests ────────────────────────────────────────────
    if need("033_approval_requests"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS approval_requests (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                policy_id           INTEGER REFERENCES approval_policies(id) ON DELETE SET NULL,
                policy_name         TEXT NOT NULL,
                module              TEXT NOT NULL,
                entity_id           INTEGER NOT NULL,
                entity_label        TEXT,
                trigger_action      TEXT NOT NULL,
                entity_snapshot     TEXT,
                status              TEXT NOT NULL DEFAULT 'pending',
                approval_type       TEXT NOT NULL DEFAULT 'single',
                current_step        INTEGER NOT NULL DEFAULT 1,
                total_steps         INTEGER NOT NULL DEFAULT 1,
                requested_by        INTEGER REFERENCES users(id) ON DELETE SET NULL,
                requested_at        TEXT NOT NULL,
                resolved_at         TEXT,
                resolved_by         INTEGER REFERENCES users(id) ON DELETE SET NULL,
                resolution_comment  TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_appreq_status ON approval_requests(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_appreq_module ON approval_requests(module, entity_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_appreq_req_by ON approval_requests(requested_by)")
        done("033_approval_requests")

    # ── 034: approval steps ───────────────────────────────────────────────
    if need("034_approval_steps"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS approval_steps (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id       INTEGER NOT NULL REFERENCES approval_requests(id) ON DELETE CASCADE,
                step_number      INTEGER NOT NULL,
                approver_role    TEXT NOT NULL,
                approver_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                status           TEXT NOT NULL DEFAULT 'pending',
                acted_at         TEXT,
                comment          TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_appstep_request ON approval_steps(request_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_appstep_req_step ON approval_steps(request_id, step_number)")
        done("034_approval_steps")

    # Purge login_attempts older than 90 days to prevent table bloat
    c.execute("DELETE FROM login_attempts WHERE attempted_at < datetime('now', '-90 days')")

    # ── 035: milestone soft-delete ────────────────────────────────────────
    if need("035_milestone_archived_at"):
        try:
            c.execute("ALTER TABLE planning_milestones ADD COLUMN archived_at TEXT")
        except Exception:
            pass
        done("035_milestone_archived_at")

    # ── 036: expense status column ────────────────────────────────────────
    if need("036_expense_status"):
        try:
            c.execute("ALTER TABLE expenses ADD COLUMN status TEXT NOT NULL DEFAULT 'Recorded'")
        except Exception:
            pass
        done("036_expense_status")

    # ── 037: approval comment thread ──────────────────────────────────────
    if need("037_approval_comments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS approval_comments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id  INTEGER NOT NULL REFERENCES approval_requests(id) ON DELETE CASCADE,
                user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
                comment     TEXT NOT NULL,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_appcomment_request ON approval_comments(request_id)")
        done("037_approval_comments")

    # ── 038: backfill legacy users.role from assigned RBAC role ───────────
    # Historically users.role was hardcoded to 'user'; approval routing needs
    # it to mirror roles.name. Sync existing rows once.
    if need("038_backfill_user_roles"):
        try:
            c.execute("""
                UPDATE users
                SET role = (SELECT r.name FROM roles r WHERE r.id = users.role_id)
                WHERE role_id IS NOT NULL
                  AND (SELECT r.name FROM roles r WHERE r.id = users.role_id) IS NOT NULL
            """)
        except Exception:
            pass
        done("038_backfill_user_roles")

    # ── 039: HR — departments ─────────────────────────────────────────────
    if need("039_hr_departments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_departments (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                name           TEXT NOT NULL,
                description    TEXT,
                archived_at    TEXT,
                archive_reason TEXT,
                created_at     TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_dept_archived ON hr_departments(archived_at)")
        done("039_hr_departments")

    # ── 040: HR — employees ───────────────────────────────────────────────
    if need("040_hr_employees"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_employees (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_code   TEXT,
                full_name       TEXT NOT NULL,
                job_title       TEXT,
                department_id   INTEGER REFERENCES hr_departments(id) ON DELETE SET NULL,
                employment_type TEXT NOT NULL DEFAULT 'Full-time',
                status          TEXT NOT NULL DEFAULT 'Active',
                hire_date       TEXT,
                end_date        TEXT,
                email           TEXT,
                phone           TEXT,
                salary          REAL DEFAULT 0,
                manager_id      INTEGER REFERENCES hr_employees(id) ON DELETE SET NULL,
                user_id         INTEGER REFERENCES users(id) ON DELETE SET NULL,
                address         TEXT,
                notes           TEXT,
                archived_at     TEXT,
                archive_reason  TEXT,
                created_at      TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_emp_dept     ON hr_employees(department_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_emp_status   ON hr_employees(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_emp_archived ON hr_employees(archived_at)")
        done("040_hr_employees")

    # ── 041: HR — leave requests ──────────────────────────────────────────
    if need("041_hr_leave_requests"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_leave_requests (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER NOT NULL REFERENCES hr_employees(id) ON DELETE CASCADE,
                leave_type  TEXT NOT NULL DEFAULT 'Annual',
                start_date  TEXT NOT NULL,
                end_date    TEXT NOT NULL,
                days        REAL NOT NULL DEFAULT 0,
                reason      TEXT,
                status      TEXT NOT NULL DEFAULT 'Pending',
                reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                reviewed_at TEXT,
                review_note TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_leave_emp    ON hr_leave_requests(employee_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_leave_status ON hr_leave_requests(status)")
        done("041_hr_leave_requests")

    # ── 042: dual-currency — manual exchange-rate history ─────────────────
    if need("042_exchange_rates"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS exchange_rates (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                rate        REAL NOT NULL,
                set_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
                set_by_name TEXT,
                note        TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_exchange_rates_created ON exchange_rates(created_at)")
        done("042_exchange_rates")

    # ── 043: multi-currency payments ──────────────────────────────────────
    # A payment may be tendered in LBP. `amount` stays the USD value applied
    # to the invoice balance; the new columns record what the client handed
    # over and the rate used.
    if need("043_payment_currency"):
        for ddl in (
            "ALTER TABLE invoice_payments ADD COLUMN paid_currency TEXT NOT NULL DEFAULT 'USD'",
            "ALTER TABLE invoice_payments ADD COLUMN paid_amount REAL",
            "ALTER TABLE invoice_payments ADD COLUMN exchange_rate REAL",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass
        try:
            c.execute("UPDATE invoice_payments SET paid_amount = amount WHERE paid_amount IS NULL")
        except Exception:
            pass
        done("043_payment_currency")

    # ── 044: tax rates configuration table ────────────────────────────────
    # Admin-managed list of named tax rates. Replaces the single
    # `default_tax_rate` setting; `tax_enabled` stays the master on/off switch.
    if need("044_tax_rates"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS tax_rates (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                rate        REAL    NOT NULL DEFAULT 0,
                tax_type    TEXT    NOT NULL DEFAULT 'standard',
                is_default  INTEGER NOT NULL DEFAULT 0,
                is_active   INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
            )
        """)
        # Seed from the legacy single-rate setting so existing installs keep
        # their VAT rate; add zero-rated / exempt rows for per-line exemptions.
        if not c.execute("SELECT 1 FROM tax_rates LIMIT 1").fetchone():
            row = c.execute("SELECT value FROM settings WHERE key='default_tax_rate'").fetchone()
            try:
                std = float(row[0]) if row and row[0] else 11.0
            except (TypeError, ValueError):
                std = 11.0
            if std <= 0:
                std = 11.0
            std_label = f"VAT {std:g}%"
            c.execute("INSERT INTO tax_rates (name, rate, tax_type, is_default, is_active, created_at) "
                      "VALUES (?,?,'standard',1,1,datetime('now'))", (std_label, std))
            c.execute("INSERT INTO tax_rates (name, rate, tax_type, is_default, is_active, created_at) "
                      "VALUES ('Zero-rated',0,'zero',0,1,datetime('now'))")
            c.execute("INSERT INTO tax_rates (name, rate, tax_type, is_default, is_active, created_at) "
                      "VALUES ('Exempt',0,'exempt',0,1,datetime('now'))")
        done("044_tax_rates")

    # ── 045: per-line and per-document tax columns ────────────────────────
    # Line items carry a tax rate snapshot + computed tax amount; documents
    # store the rolled-up subtotal / tax_total. `invoices.amount` and
    # `quotations.total` keep their existing meaning (grand total / subtotal).
    if need("045_line_item_tax"):
        for ddl in (
            "ALTER TABLE invoice_items   ADD COLUMN tax_rate_id INTEGER",
            "ALTER TABLE invoice_items   ADD COLUMN tax_rate REAL NOT NULL DEFAULT 0",
            "ALTER TABLE invoice_items   ADD COLUMN tax_amount REAL NOT NULL DEFAULT 0",
            "ALTER TABLE quotation_items ADD COLUMN tax_rate_id INTEGER",
            "ALTER TABLE quotation_items ADD COLUMN tax_rate REAL NOT NULL DEFAULT 0",
            "ALTER TABLE quotation_items ADD COLUMN tax_amount REAL NOT NULL DEFAULT 0",
            "ALTER TABLE invoices   ADD COLUMN subtotal  REAL NOT NULL DEFAULT 0",
            "ALTER TABLE invoices   ADD COLUMN tax_total REAL NOT NULL DEFAULT 0",
            "ALTER TABLE quotations ADD COLUMN tax_total REAL NOT NULL DEFAULT 0",
            "ALTER TABLE purchases  ADD COLUMN tax_rate_id INTEGER",
            "ALTER TABLE purchases  ADD COLUMN tax_rate REAL NOT NULL DEFAULT 0",
            "ALTER TABLE purchases  ADD COLUMN tax_amount REAL NOT NULL DEFAULT 0",
            "ALTER TABLE expenses   ADD COLUMN tax_rate_id INTEGER",
            "ALTER TABLE expenses   ADD COLUMN tax_rate REAL NOT NULL DEFAULT 0",
            "ALTER TABLE expenses   ADD COLUMN tax_amount REAL NOT NULL DEFAULT 0",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass
        # Backfill from the legacy global rate so historical documents stay
        # consistent with what the VAT report showed before this migration.
        en = c.execute("SELECT value FROM settings WHERE key='tax_enabled'").fetchone()
        rr = c.execute("SELECT value FROM settings WHERE key='default_tax_rate'").fetchone()
        try:
            legacy_rate = float(rr[0]) if (en and en[0] == '1' and rr and rr[0]) else 0.0
        except (TypeError, ValueError):
            legacy_rate = 0.0
        if legacy_rate > 0:
            drow = c.execute("SELECT id FROM tax_rates WHERE is_default=1 LIMIT 1").fetchone()
            drid = drow[0] if drow else None
            frac = legacy_rate / 100.0
            mult = 1.0 + frac
            try:
                c.execute("UPDATE invoice_items   SET tax_rate_id=?, tax_rate=?, "
                          "tax_amount=ROUND(quantity*unit_price*?,2)", (drid, legacy_rate, frac))
                c.execute("UPDATE quotation_items SET tax_rate_id=?, tax_rate=?, "
                          "tax_amount=ROUND(quantity*unit_price*?,2)", (drid, legacy_rate, frac))
                # invoices.amount is tax-inclusive; quotations.total is the net subtotal.
                c.execute("UPDATE invoices SET "
                          "tax_total=COALESCE((SELECT ROUND(SUM(tax_amount),2) FROM invoice_items "
                          "  WHERE invoice_id=invoices.id),0), "
                          "subtotal=amount-COALESCE((SELECT ROUND(SUM(tax_amount),2) FROM invoice_items "
                          "  WHERE invoice_id=invoices.id),0)")
                c.execute("UPDATE quotations SET "
                          "tax_total=COALESCE((SELECT ROUND(SUM(tax_amount),2) FROM quotation_items "
                          "  WHERE quotation_id=quotations.id),0)")
                c.execute("UPDATE expenses SET tax_amount=ROUND(amount-amount/?,2)", (mult,))
            except Exception:
                pass
        else:
            # Tax was off — subtotal simply equals the stored amount.
            try:
                c.execute("UPDATE invoices SET subtotal=amount")
            except Exception:
                pass
        done("045_line_item_tax")

    # ── 046: barcode / SKU on inventory items ─────────────────────────────
    # Lets the POS register scan or type a code to add an item instantly.
    if need("046_inventory_barcode"):
        if "barcode" not in cols("inventory"):
            c.execute("ALTER TABLE inventory ADD COLUMN barcode TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_barcode ON inventory(barcode)")
        done("046_inventory_barcode")

    # ── 047: POS register / cash-drawer sessions ──────────────────────────
    if need("047_pos_sessions"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS pos_sessions (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                cashier_id    INTEGER NOT NULL REFERENCES users(id),
                cashier_name  TEXT,
                status        TEXT    NOT NULL DEFAULT 'open',   -- 'open' | 'closed'
                opening_float REAL    NOT NULL DEFAULT 0,
                closing_count REAL,
                expected_cash REAL,
                variance      REAL,
                note          TEXT,
                opened_at     TEXT    NOT NULL,
                closed_at     TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_sessions_cashier ON pos_sessions(cashier_id, status)")
        done("047_pos_sessions")

    # ── 048: POS sales — one row per completed checkout ───────────────────
    # The financial record is a real `invoices` row; this table links the sale
    # to its register session and holds POS-only fields (tendered / change).
    if need("048_pos_sales"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS pos_sales (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id      INTEGER NOT NULL REFERENCES pos_sessions(id),
                invoice_id      INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
                cashier_id      INTEGER NOT NULL REFERENCES users(id),
                cashier_name    TEXT,
                payment_method  TEXT    NOT NULL DEFAULT 'Cash',     -- 'Cash' | 'Card'
                paid_currency   TEXT    NOT NULL DEFAULT 'USD',      -- 'USD' | 'LBP'
                amount_tendered REAL    NOT NULL DEFAULT 0,          -- in paid_currency
                change_given    REAL    NOT NULL DEFAULT 0,          -- in paid_currency
                total_usd       REAL    NOT NULL DEFAULT 0,
                status          TEXT    NOT NULL DEFAULT 'completed',-- 'completed' | 'returned'
                returned_at     TEXT,
                created_at      TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_sales_session ON pos_sales(session_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_sales_invoice ON pos_sales(invoice_id)")
        done("048_pos_sales")

    # ── 049: POS sale items — inventory linkage for restock-on-return ─────
    # Financial line data lives in `invoice_items`; this records which
    # inventory row each line drew from (NULL for free-text service lines).
    if need("049_pos_sale_items"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS pos_sale_items (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                pos_sale_id     INTEGER NOT NULL REFERENCES pos_sales(id) ON DELETE CASCADE,
                invoice_item_id INTEGER REFERENCES invoice_items(id) ON DELETE SET NULL,
                inventory_id    INTEGER REFERENCES inventory(id),
                name            TEXT    NOT NULL,
                quantity        REAL    NOT NULL DEFAULT 1,
                unit_price      REAL    NOT NULL DEFAULT 0,
                line_type       TEXT    NOT NULL DEFAULT 'product'  -- 'product' | 'service'
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_sale_items_sale ON pos_sale_items(pos_sale_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_sale_items_inv  ON pos_sale_items(inventory_id)")
        done("049_pos_sale_items")

    # ── 050: POS returns / refunds ────────────────────────────────────────
    if need("050_pos_returns"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS pos_returns (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                pos_sale_id   INTEGER NOT NULL REFERENCES pos_sales(id),
                session_id    INTEGER NOT NULL REFERENCES pos_sessions(id),
                invoice_id    INTEGER NOT NULL REFERENCES invoices(id),
                cashier_id    INTEGER NOT NULL REFERENCES users(id),
                refund_amount REAL    NOT NULL DEFAULT 0,
                reason        TEXT,
                created_at    TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_returns_sale ON pos_returns(pos_sale_id)")
        done("050_pos_returns")

    # ── 051: retail sale price on inventory items ─────────────────────────
    # The price the POS rings an item up at (VAT-inclusive). `unit_cost` stays
    # the landed cost used for stock valuation and COGS.
    if need("051_inventory_sale_price"):
        if "sale_price" not in cols("inventory"):
            c.execute("ALTER TABLE inventory ADD COLUMN sale_price REAL NOT NULL DEFAULT 0")
        done("051_inventory_sale_price")

    # ── 052: per-line discount on invoice items ───────────────────────────
    # Total discount applied to the line (line markdown + the line's share of
    # any order-level discount). Informational — `unit_price` is already the
    # post-discount net, so existing invoice readers stay correct.
    if need("052_invoice_item_discount"):
        if "discount" not in cols("invoice_items"):
            c.execute("ALTER TABLE invoice_items ADD COLUMN discount REAL NOT NULL DEFAULT 0")
        done("052_invoice_item_discount")

    # ── 053: POS pricing — discounts & cost of goods sold ─────────────────
    if need("053_pos_pricing"):
        for ddl in (
            "ALTER TABLE pos_sales ADD COLUMN discount_total REAL NOT NULL DEFAULT 0",
            "ALTER TABLE pos_sales ADD COLUMN cogs_total     REAL NOT NULL DEFAULT 0",
            "ALTER TABLE pos_sale_items ADD COLUMN discount   REAL NOT NULL DEFAULT 0",
            "ALTER TABLE pos_sale_items ADD COLUMN unit_cost  REAL NOT NULL DEFAULT 0",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass
        done("053_pos_pricing")

    # ── 054: cash drawers / tills ─────────────────────────────────────────
    # Named cash points reconciled daily. Exactly one drawer may carry
    # `auto_capture` — it receives the day's automatic business cash.
    if need("054_cash_drawers"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS cash_drawers (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                name         TEXT    NOT NULL UNIQUE,
                is_active    INTEGER NOT NULL DEFAULT 1,
                auto_capture INTEGER NOT NULL DEFAULT 0,
                created_at   TEXT    NOT NULL
            )
        """)
        if not c.execute("SELECT 1 FROM cash_drawers LIMIT 1").fetchone():
            c.execute("INSERT INTO cash_drawers (name, is_active, auto_capture, created_at) "
                      "VALUES ('Main Till', 1, 1, datetime('now'))")
        done("054_cash_drawers")

    # ── 055: daily cash reconciliations (one per drawer per day) ──────────
    if need("055_cash_reconciliations"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS cash_reconciliations (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                drawer_id       INTEGER NOT NULL REFERENCES cash_drawers(id),
                business_date   TEXT    NOT NULL,
                opening_balance REAL    NOT NULL DEFAULT 0,
                counted_cash    REAL,
                expected_cash   REAL,
                variance        REAL,
                status          TEXT    NOT NULL DEFAULT 'open',   -- 'open' | 'closed'
                note            TEXT,
                opened_by       INTEGER REFERENCES users(id),
                opened_by_name  TEXT,
                opened_at       TEXT    NOT NULL,
                closed_by       INTEGER REFERENCES users(id),
                closed_by_name  TEXT,
                closed_at       TEXT,
                UNIQUE(drawer_id, business_date)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_cash_recon_drawer "
                  "ON cash_reconciliations(drawer_id, business_date)")
        done("055_cash_reconciliations")

    # ── 056: manual cash movements within a reconciliation ────────────────
    if need("056_cash_movements"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS cash_movements (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                reconciliation_id INTEGER NOT NULL REFERENCES cash_reconciliations(id) ON DELETE CASCADE,
                direction         TEXT    NOT NULL,            -- 'in' | 'out'
                amount            REAL    NOT NULL,
                category          TEXT,
                description       TEXT,
                created_by        INTEGER REFERENCES users(id),
                created_by_name   TEXT,
                created_at        TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_cash_movements_recon "
                  "ON cash_movements(reconciliation_id)")
        done("056_cash_movements")

    # ── 057: payment method on expenses ───────────────────────────────────
    # Lets the daily cash reconciliation auto-capture cash-paid expenses.
    if need("057_expense_payment_method"):
        if "payment_method" not in cols("expenses"):
            c.execute("ALTER TABLE expenses ADD COLUMN payment_method TEXT")
        done("057_expense_payment_method")

    # ── 058: attribute cash to a specific drawer ──────────────────────────
    # A cash payment / expense may name the drawer it belongs to. Untagged
    # cash (cash_drawer_id NULL) falls back to the default drawer.
    if need("058_cash_drawer_attribution"):
        for ddl in (
            "ALTER TABLE invoice_payments ADD COLUMN cash_drawer_id INTEGER",
            "ALTER TABLE expenses        ADD COLUMN cash_drawer_id INTEGER",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass
        done("058_cash_drawer_attribution")

    # ── 059: dual-currency cash reconciliation (USD + LBP) ────────────────
    # A drawer physically holds USD notes AND LBP notes — two separate cash
    # balances that are never summed. Each currency keeps its own opening,
    # counted, expected and variance; each movement carries its currency.
    if need("059_cash_dual_currency"):
        for ddl in (
            "ALTER TABLE cash_reconciliations ADD COLUMN opening_balance_lbp REAL NOT NULL DEFAULT 0",
            "ALTER TABLE cash_reconciliations ADD COLUMN counted_cash_lbp    REAL",
            "ALTER TABLE cash_reconciliations ADD COLUMN expected_cash_lbp   REAL",
            "ALTER TABLE cash_reconciliations ADD COLUMN variance_lbp        REAL",
            "ALTER TABLE cash_movements ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass
        done("059_cash_dual_currency")

    # ── 060: dual-currency POS register sessions ──────────────────────────
    # A cashier counts the USD float and the LBP float separately at open and
    # close — two independent drawer positions, two variances.
    if need("060_pos_session_dual_currency"):
        for ddl in (
            "ALTER TABLE pos_sessions ADD COLUMN opening_float_lbp REAL NOT NULL DEFAULT 0",
            "ALTER TABLE pos_sessions ADD COLUMN closing_count_lbp REAL",
            "ALTER TABLE pos_sessions ADD COLUMN expected_cash_lbp REAL",
            "ALTER TABLE pos_sessions ADD COLUMN variance_lbp      REAL",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass
        done("060_pos_session_dual_currency")

    # ── 061: manufacturing — bills of materials ───────────────────────────
    # A BOM is a recipe: a finished inventory item produced from component
    # inventory items. `output_quantity` is the batch yield; `labor_cost` is
    # the per-batch labour/overhead added on top of material cost.
    if need("061_boms"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS boms (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                name                TEXT    NOT NULL,
                output_inventory_id INTEGER NOT NULL REFERENCES inventory(id),
                output_quantity     REAL    NOT NULL DEFAULT 1,
                labor_cost          REAL    NOT NULL DEFAULT 0,
                notes               TEXT,
                is_active           INTEGER NOT NULL DEFAULT 1,
                archived_at         TEXT,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_boms_output ON boms(output_inventory_id)")
        done("061_boms")

    # ── 062: BOM component lines ──────────────────────────────────────────
    if need("062_bom_components"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS bom_components (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                bom_id                 INTEGER NOT NULL REFERENCES boms(id) ON DELETE CASCADE,
                component_inventory_id INTEGER NOT NULL REFERENCES inventory(id),
                quantity               REAL    NOT NULL DEFAULT 1
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_bom_components_bom ON bom_components(bom_id)")
        done("062_bom_components")

    # ── 063: production orders ────────────────────────────────────────────
    # Costs (materials / total / unit) are computed and frozen at completion.
    if need("063_production_orders"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS production_orders (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                order_number        TEXT    UNIQUE NOT NULL,
                bom_id              INTEGER REFERENCES boms(id),
                output_inventory_id INTEGER NOT NULL REFERENCES inventory(id),
                quantity            REAL    NOT NULL DEFAULT 1,
                status              TEXT    NOT NULL DEFAULT 'Draft',
                labor_cost          REAL    NOT NULL DEFAULT 0,
                materials_cost      REAL    NOT NULL DEFAULT 0,
                total_cost          REAL    NOT NULL DEFAULT 0,
                unit_cost           REAL    NOT NULL DEFAULT 0,
                notes               TEXT,
                started_at          TEXT,
                completed_at        TEXT,
                cancelled_at        TEXT,
                cancel_reason       TEXT,
                archived_at         TEXT,
                created_by          INTEGER REFERENCES users(id),
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_production_orders_status ON production_orders(status)")
        done("063_production_orders")

    # ── 064: production order component requirements (BOM snapshot) ───────
    # Snapshotted + scaled at order creation; unit_cost / line_cost are filled
    # in at completion from the component's cost at that moment.
    if need("064_production_order_items"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS production_order_items (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                production_order_id    INTEGER NOT NULL REFERENCES production_orders(id) ON DELETE CASCADE,
                component_inventory_id INTEGER REFERENCES inventory(id),
                name                   TEXT    NOT NULL,
                quantity_required      REAL    NOT NULL DEFAULT 0,
                unit_cost              REAL    NOT NULL DEFAULT 0,
                line_cost              REAL    NOT NULL DEFAULT 0
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_production_order_items_order "
                  "ON production_order_items(production_order_id)")
        done("064_production_order_items")

    # ── 065: fixed assets register ────────────────────────────────────────
    # Capital assets tracked for straight-line depreciation. Each posted
    # depreciation period writes a row to `expenses` (category 'Depreciation')
    # so it flows into the Finance P&L exactly like any other cost.
    if need("065_fixed_assets"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS fixed_assets (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_code               TEXT    UNIQUE NOT NULL,
                name                     TEXT    NOT NULL,
                category                 TEXT,
                description              TEXT,
                acquisition_cost         REAL    NOT NULL DEFAULT 0,
                acquisition_date         TEXT    NOT NULL,
                in_service_date          TEXT,
                depreciation_method      TEXT    NOT NULL DEFAULT 'straight_line',
                useful_life_months       INTEGER NOT NULL DEFAULT 0,
                salvage_value            REAL    NOT NULL DEFAULT 0,
                accumulated_depreciation REAL    NOT NULL DEFAULT 0,
                last_depreciated_period  TEXT,
                status                   TEXT    NOT NULL DEFAULT 'Active',
                supplier_id              INTEGER REFERENCES suppliers(id),
                disposal_date            TEXT,
                disposal_proceeds        REAL,
                disposal_reason          TEXT,
                archived_at              TEXT,
                created_by               INTEGER REFERENCES users(id),
                created_at               TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_fixed_assets_status ON fixed_assets(status)")
        done("065_fixed_assets")

    # ── 066: asset depreciation ledger ────────────────────────────────────
    # One immutable row per asset per posted month, linked to the expense row
    # it generated. UNIQUE(asset_id, period) makes posting idempotent.
    if need("066_asset_depreciation"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS asset_depreciation (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_id          INTEGER NOT NULL REFERENCES fixed_assets(id) ON DELETE CASCADE,
                period            TEXT    NOT NULL,
                amount            REAL    NOT NULL DEFAULT 0,
                accumulated_after REAL    NOT NULL DEFAULT 0,
                book_value_after  REAL    NOT NULL DEFAULT 0,
                expense_id        INTEGER REFERENCES expenses(id),
                posted_at         TEXT    NOT NULL,
                posted_by         INTEGER REFERENCES users(id),
                UNIQUE(asset_id, period)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_asset_depreciation_asset ON asset_depreciation(asset_id)")
        done("066_asset_depreciation")

    # ── 067: recurring expense templates ──────────────────────────────────
    # A template that generates real `expenses` rows on its schedule. The
    # template itself never appears in financial totals — only the rows it
    # produces do, so there is a single source of truth.
    if need("067_recurring_expenses"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recurring_expenses (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                name                TEXT    NOT NULL,
                category            TEXT    NOT NULL,
                description         TEXT,
                amount              REAL    NOT NULL DEFAULT 0,
                frequency           TEXT    NOT NULL DEFAULT 'monthly',
                start_date          TEXT    NOT NULL,
                end_date            TEXT,
                next_run_date       TEXT    NOT NULL,
                last_generated_date TEXT,
                project_id          INTEGER REFERENCES projects(id),
                payment_method      TEXT,
                tax_rate_id         INTEGER REFERENCES tax_rates(id),
                is_active           INTEGER NOT NULL DEFAULT 1,
                archived_at         TEXT,
                created_by          INTEGER REFERENCES users(id),
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recurring_expenses_active ON recurring_expenses(is_active)")
        done("067_recurring_expenses")

    # ── 068-069: trace generated expenses back to their source ────────────
    add_col("068_expense_recurring_id", "expenses", "recurring_expense_id",
            "ALTER TABLE expenses ADD COLUMN recurring_expense_id INTEGER REFERENCES recurring_expenses(id)")
    add_col("069_expense_fixed_asset_id", "expenses", "fixed_asset_id",
            "ALTER TABLE expenses ADD COLUMN fixed_asset_id INTEGER REFERENCES fixed_assets(id)")

    # ═══ Manufacturing v2 ═════════════════════════════════════════════════
    # Each block adds several columns; ALTER cannot bind identifiers so the
    # DDL is fixed-literal, guarded by an existence check.
    def _add_cols(migration, specs):
        """specs = [(table, column, ddl), ...]  — apply missing columns once."""
        if not need(migration):
            return
        tables = all_tables()
        for tbl, col, ddl in specs:
            if tbl in tables and col not in cols(tbl):
                c.execute(ddl)
        done(migration)

    # ── 070: product types + material reservation on inventory ────────────
    _add_cols("070_mfg_inventory", [
        ("inventory", "product_type",
         "ALTER TABLE inventory ADD COLUMN product_type TEXT"),
        ("inventory", "reserved_quantity",
         "ALTER TABLE inventory ADD COLUMN reserved_quantity REAL NOT NULL DEFAULT 0"),
    ])

    # ── 071: BOM versioning, overhead and revision notes ──────────────────
    _add_cols("071_mfg_boms", [
        ("boms", "version",
         "ALTER TABLE boms ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
        ("boms", "bom_group_id",
         "ALTER TABLE boms ADD COLUMN bom_group_id INTEGER"),
        ("boms", "overhead_cost",
         "ALTER TABLE boms ADD COLUMN overhead_cost REAL NOT NULL DEFAULT 0"),
        ("boms", "revision_note",
         "ALTER TABLE boms ADD COLUMN revision_note TEXT"),
    ])
    if need("072_mfg_bom_group_backfill"):
        if "boms" in all_tables() and "bom_group_id" in cols("boms"):
            c.execute("UPDATE boms SET bom_group_id = id WHERE bom_group_id IS NULL")
        done("072_mfg_bom_group_backfill")

    # ── 073: per-component scrap allowance ────────────────────────────────
    _add_cols("073_mfg_bom_components", [
        ("bom_components", "scrap_pct",
         "ALTER TABLE bom_components ADD COLUMN scrap_pct REAL NOT NULL DEFAULT 0"),
    ])

    # ── 074: production-order lifecycle + costing + variance ──────────────
    _add_cols("074_mfg_orders", [
        ("production_orders", "quantity_produced",
         "ALTER TABLE production_orders ADD COLUMN quantity_produced REAL"),
        ("production_orders", "overhead_cost",
         "ALTER TABLE production_orders ADD COLUMN overhead_cost REAL NOT NULL DEFAULT 0"),
        ("production_orders", "scrap_cost",
         "ALTER TABLE production_orders ADD COLUMN scrap_cost REAL NOT NULL DEFAULT 0"),
        ("production_orders", "confirmed_at",
         "ALTER TABLE production_orders ADD COLUMN confirmed_at TEXT"),
        ("production_orders", "bom_version",
         "ALTER TABLE production_orders ADD COLUMN bom_version INTEGER"),
    ])

    # ── 075: per-line actual consumption + scrap (variance tracking) ──────
    _add_cols("075_mfg_order_items", [
        ("production_order_items", "quantity_consumed",
         "ALTER TABLE production_order_items ADD COLUMN quantity_consumed REAL"),
        ("production_order_items", "quantity_scrapped",
         "ALTER TABLE production_order_items ADD COLUMN quantity_scrapped REAL NOT NULL DEFAULT 0"),
        ("production_order_items", "scrap_pct",
         "ALTER TABLE production_order_items ADD COLUMN scrap_pct REAL NOT NULL DEFAULT 0"),
    ])

    # ── 076: module-request inbox ─────────────────────────────────────────
    # Captures prospect submissions from the public /discover configurator:
    # a card-grid of business-friendly modules → company + contact details
    # + the JSON list of selected module keys. Status moves new → contacted
    # → converted (or archived) as the sales conversation progresses.
    if need("076_module_requests"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS module_requests (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                company           TEXT    NOT NULL,
                contact_name      TEXT    NOT NULL,
                email             TEXT,
                phone             TEXT,
                country           TEXT,
                employee_count    TEXT,                 -- "1-5", "6-20", ...
                industry          TEXT,
                selected_modules  TEXT    NOT NULL,     -- JSON array of module keys
                notes             TEXT,
                status            TEXT    NOT NULL DEFAULT 'new',
                ip_address        TEXT,
                user_agent        TEXT,
                created_at        TEXT    NOT NULL DEFAULT (datetime('now')),
                contacted_at      TEXT,
                converted_at      TEXT,
                archived_at       TEXT,
                internal_notes    TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_module_requests_status "
                  "ON module_requests(status)")
        done("076_module_requests")

    # ── 077: standalone planning events ───────────────────────────────────
    # Calendar in the Planning module shows user-planned events (meetings,
    # reminders, deadlines), NOT project tasks — the Gantt + Board + List
    # views already cover those. Events are independent of projects: any
    # signed-in user with planning.view can read; create/edit/delete is
    # gated by the usual planning permissions. A single date is required;
    # end_date is optional for multi-day events; start_time/end_time are
    # optional and only used when all_day is 0.
    if need("077_planning_events"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS planning_events (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                title        TEXT    NOT NULL,
                description  TEXT,
                start_date   TEXT    NOT NULL,
                end_date     TEXT,                      -- nullable; defaults to start_date
                start_time   TEXT,                      -- 'HH:MM' or NULL
                end_time     TEXT,                      -- 'HH:MM' or NULL
                all_day      INTEGER NOT NULL DEFAULT 1,
                color        TEXT,                      -- hex; NULL → use accent
                owner_id     INTEGER,                   -- creator (FK to users.id)
                owner_name   TEXT,                      -- denormalised for display
                created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
                updated_at   TEXT,
                archived_at  TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_planning_events_start_date "
                  "ON planning_events(start_date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_planning_events_owner "
                  "ON planning_events(owner_id)")
        done("077_planning_events")

    # ── 078: announcement system ──────────────────────────────────────────
    # Internal announcements broadcast top-down by users who hold the
    # `announcements.create` permission. Recipients are materialised at
    # publish time so we can compute per-user unread counts and
    # acknowledgement progress with simple JOINs. New users joining later
    # do not retroactively receive historical announcements — that is the
    # intended scope for an internal-comms tool.
    if need("078_announcements"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS announcements (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                title             TEXT    NOT NULL,
                body              TEXT    NOT NULL,
                priority          TEXT    NOT NULL DEFAULT 'medium',  -- low|medium|high|critical
                audience_type     TEXT    NOT NULL,                   -- all|roles|users
                audience_payload  TEXT,                                -- JSON list of role_ids/user_ids; NULL when audience_type='all'
                requires_ack      INTEGER NOT NULL DEFAULT 0,
                pinned            INTEGER NOT NULL DEFAULT 0,
                author_id         INTEGER NOT NULL,
                author_name       TEXT,
                published_at      TEXT    NOT NULL DEFAULT (datetime('now')),
                expires_at        TEXT,                                -- nullable; auto-archived after this date
                archived_at       TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS announcement_recipients (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                announcement_id INTEGER NOT NULL REFERENCES announcements(id),
                user_id         INTEGER NOT NULL REFERENCES users(id),
                read_at         TEXT,
                acknowledged_at TEXT,
                UNIQUE(announcement_id, user_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS announcement_comments (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                announcement_id INTEGER NOT NULL REFERENCES announcements(id),
                author_id       INTEGER NOT NULL REFERENCES users(id),
                author_name     TEXT,
                body            TEXT    NOT NULL,
                created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
                deleted_at      TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_ann_pub        ON announcements(published_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ann_archived   ON announcements(archived_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ann_rec_user   ON announcement_recipients(user_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ann_rec_ann    ON announcement_recipients(announcement_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ann_cmt_ann    ON announcement_comments(announcement_id)")
        done("078_announcements")

    # ── 079: attendees on planning_events ─────────────────────────────────
    # Stored as a comma-separated string of user IDs (e.g. "3,7,12"). Lets
    # the creator invite teammates so a notification fires for the people
    # who actually need to know about the meeting, while keeping personal
    # reminders (no attendees) a no-op for the rest of the team.
    add_col("079_event_attendees", "planning_events", "attendees",
            "ALTER TABLE planning_events ADD COLUMN attendees TEXT DEFAULT NULL")

    # ── 080: admin-tier role flag ─────────────────────────────────────────
    # Marks a role as having administrative access (users/roles/settings/audit/
    # backups) WITHOUT being a vendor superadmin. Drives the "Business Owner"
    # role: full admin EXCEPT the module marketplace (Module Requests +
    # enabled_modules), which stays superadmin-only.
    add_col("080_roles_is_admin", "roles", "is_admin",
            "ALTER TABLE roles ADD COLUMN is_admin INTEGER DEFAULT 0")

    # ── 081: drop the stale enabled_modules row ───────────────────────────
    # `enabled_modules` is no longer a runtime setting — it lives in
    # `backend/vendor_config.py` as an immutable build-time constant. Old
    # installs may still carry a row in `settings` from the pre-081 era.
    # The settings GET endpoint already ignores it (overrides with the
    # constant), but we delete the row so a future operator inspecting the
    # DB isn't misled by a value that has no effect.
    if need("081_drop_enabled_modules_setting"):
        c.execute("DELETE FROM settings WHERE key='enabled_modules'")
        done("081_drop_enabled_modules_setting")

    # ── 082: drop the module_requests table ───────────────────────────────
    # The Module Requests inbox no longer exists in the customer's ERP —
    # it has been moved to the vendor-hosted marketing site. Any data
    # collected pre-082 is dropped along with the table.
    if need("082_drop_module_requests_table"):
        c.execute("DROP TABLE IF EXISTS module_requests")
        done("082_drop_module_requests_table")

    # ── 083: rolled back — invoice write-off ──────────────────────────────
    # The feature was retracted to keep invoice settlement auditable: every
    # closed invoice now must be backed by actual `invoice_payments` rows,
    # never a phantom write-off amount. We drop the columns on installs
    # that briefly had them so the schema stays clean. SQLite supports
    # ALTER TABLE DROP COLUMN since 3.35; the try/except handles older
    # SQLite and fresh installs that never had the columns in the first
    # place — both are harmless no-ops.
    if need("083_drop_invoice_writeoff"):
        for col in ("written_off", "writeoff_reason"):
            try:
                c.execute(f"ALTER TABLE invoices DROP COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        done("083_drop_invoice_writeoff")

    # ── 084: archive_reason for CRM & Planning entities ───────────────────
    # CRM leads/deals and Planning projects/tasks could be archived but never
    # restored — they lacked the `archive_reason` column the Archives router
    # writes and weren't registered there, so an archived row vanished from
    # every list with no way back. Add the column so the generic
    # archive/unarchive (and the Archives page) cover them like every other
    # entity. The column defaults NULL, so existing archived rows are unaffected.
    add_col("084_crm_leads_archive_reason", "crm_leads", "archive_reason",
            "ALTER TABLE crm_leads ADD COLUMN archive_reason TEXT DEFAULT NULL")
    add_col("084_crm_deals_archive_reason", "crm_deals", "archive_reason",
            "ALTER TABLE crm_deals ADD COLUMN archive_reason TEXT DEFAULT NULL")
    add_col("084_planning_projects_archive_reason", "planning_projects", "archive_reason",
            "ALTER TABLE planning_projects ADD COLUMN archive_reason TEXT DEFAULT NULL")
    add_col("084_planning_tasks_archive_reason", "planning_tasks", "archive_reason",
            "ALTER TABLE planning_tasks ADD COLUMN archive_reason TEXT DEFAULT NULL")

    # ── 085: purchases.category ────────────────────────────────────────────
    # The Purchases form/payload has always carried a `category` field, but it
    # was only ever written to the linked `inventory.category` — never stored
    # on the purchase row itself. Result: the table and filter dropdown in the
    # Purchases page were permanently empty. Persist it on the purchase too so
    # historical orders keep their classification independent of the inventory
    # item (which can be re-categorised later).
    add_col("085_purchases_category", "purchases", "category",
            "ALTER TABLE purchases ADD COLUMN category TEXT")

    # ── 086: quotations.lead_id ────────────────────────────────────────────
    # Quotations can be sent to CRM leads, not only existing clients. Add an
    # optional FK to crm_leads so a quote can be addressed to either party.
    # Conversion to invoice/project requires a real client_id — leads must be
    # converted first (the routers enforce that at runtime).
    add_col("086_quotations_lead_id", "quotations", "lead_id",
            "ALTER TABLE quotations ADD COLUMN lead_id INTEGER REFERENCES crm_leads(id)")

    # ── 087: hr_employment_changes ─────────────────────────────────────────
    # Immutable history of compensation / role / department / manager changes.
    # One row per change — a promotion may move several columns simultaneously
    # (title + salary + manager), captured atomically as one row.
    # change_type values: hire | raise | promotion | demotion | role_change
    #                     transfer | termination | adjustment
    # The PUT /api/hr/employees endpoint diffs old vs new and writes one row
    # whenever any tracked field differs (see routers/hr.py).
    if need("087_hr_employment_changes"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_employment_changes (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id         INTEGER NOT NULL REFERENCES hr_employees(id) ON DELETE CASCADE,
                effective_date      TEXT    NOT NULL,
                change_type         TEXT    NOT NULL DEFAULT 'adjustment',
                old_salary          REAL,
                new_salary          REAL,
                old_title           TEXT,
                new_title           TEXT,
                old_department_id   INTEGER REFERENCES hr_departments(id) ON DELETE SET NULL,
                new_department_id   INTEGER REFERENCES hr_departments(id) ON DELETE SET NULL,
                old_manager_id      INTEGER REFERENCES hr_employees(id)   ON DELETE SET NULL,
                new_manager_id      INTEGER REFERENCES hr_employees(id)   ON DELETE SET NULL,
                reason              TEXT,
                created_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_emp_changes_emp ON hr_employment_changes(employee_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_emp_changes_date ON hr_employment_changes(effective_date)")
        done("087_hr_employment_changes")

    # ── 088: hr_payroll_runs ───────────────────────────────────────────────
    # One row per pay period (typically a month). Lifecycle:
    #   Draft → Approved → Paid
    # `posted_expense_id` links to the single `expenses` row inserted when the
    # run is marked Paid — payroll cost flows into Finance automatically, no
    # double-entry. Cancellation deletes the linked expense if not yet paid.
    if need("088_hr_payroll_runs"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_payroll_runs (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                period_start        TEXT    NOT NULL,
                period_end          TEXT    NOT NULL,
                status              TEXT    NOT NULL DEFAULT 'Draft',
                total_gross         REAL    NOT NULL DEFAULT 0,
                total_bonuses       REAL    NOT NULL DEFAULT 0,
                total_deductions    REAL    NOT NULL DEFAULT 0,
                total_net           REAL    NOT NULL DEFAULT 0,
                posted_expense_id   INTEGER REFERENCES expenses(id) ON DELETE SET NULL,
                notes               TEXT,
                approved_at         TEXT,
                approved_by         INTEGER REFERENCES users(id) ON DELETE SET NULL,
                paid_at             TEXT,
                paid_by             INTEGER REFERENCES users(id) ON DELETE SET NULL,
                archived_at         TEXT,
                created_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_payroll_runs_status ON hr_payroll_runs(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_payroll_runs_period ON hr_payroll_runs(period_start, period_end)")
        done("088_hr_payroll_runs")

    # ── 089: hr_payroll_lines ──────────────────────────────────────────────
    # One row per (run × employee). Frozen at run creation from the employee's
    # current salary; bonuses/deductions/notes are edited on the line itself.
    if need("089_hr_payroll_lines"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_payroll_lines (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                payroll_run_id      INTEGER NOT NULL REFERENCES hr_payroll_runs(id) ON DELETE CASCADE,
                employee_id         INTEGER NOT NULL REFERENCES hr_employees(id)    ON DELETE RESTRICT,
                base_salary         REAL    NOT NULL DEFAULT 0,
                bonuses             REAL    NOT NULL DEFAULT 0,
                deductions          REAL    NOT NULL DEFAULT 0,
                net_amount          REAL    NOT NULL DEFAULT 0,
                notes               TEXT,
                created_at          TEXT    NOT NULL,
                UNIQUE (payroll_run_id, employee_id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_payroll_lines_run ON hr_payroll_lines(payroll_run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_payroll_lines_emp ON hr_payroll_lines(employee_id)")
        done("089_hr_payroll_lines")

    # ── 090: hr_employee_files ─────────────────────────────────────────────
    # PDF attachments per employee (CV, contract, other). Stored as BLOB inside
    # SQLite so the customer's install ships one self-contained DB file — no
    # extra filesystem layout to back up. Capped at 8MB / file (enforced in the
    # router). `kind` is a lightweight tag: cv | contract | other.
    if need("090_hr_employee_files"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_employee_files (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id     INTEGER NOT NULL REFERENCES hr_employees(id) ON DELETE CASCADE,
                kind            TEXT    NOT NULL DEFAULT 'other',
                filename        TEXT    NOT NULL,
                content_type    TEXT    NOT NULL DEFAULT 'application/pdf',
                size_bytes      INTEGER NOT NULL DEFAULT 0,
                data            BLOB    NOT NULL,
                uploaded_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at      TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_emp_files_emp ON hr_employee_files(employee_id)")
        done("090_hr_employee_files")

    # ── 092: recruitment_positions ─────────────────────────────────────────
    # Open job postings the company is recruiting for. An applicant is always
    # attached to a position so analytics like "30 candidates per opening"
    # are trivial. Positions are soft-deleted via archived_at.
    if need("092_recruitment_positions"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recruitment_positions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                title           TEXT    NOT NULL,
                department_id   INTEGER REFERENCES hr_departments(id) ON DELETE SET NULL,
                employment_type TEXT    NOT NULL DEFAULT 'Full-time',
                location        TEXT,
                salary_min      REAL,
                salary_max      REAL,
                headcount       INTEGER NOT NULL DEFAULT 1,
                status          TEXT    NOT NULL DEFAULT 'Open',
                description     TEXT,
                requirements    TEXT,
                posted_at       TEXT,
                closed_at       TEXT,
                created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
                archived_at     TEXT,
                created_at      TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_pos_status ON recruitment_positions(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_pos_dept   ON recruitment_positions(department_id)")
        done("092_recruitment_positions")

    # ── 093: recruitment_applicants ────────────────────────────────────────
    # Pipeline: Applied → Screening → Interview → Technical Test →
    #          Accepted / Rejected / Withdrawn
    # `converted_employee_id` is filled when an Accepted applicant is converted
    # into an hr_employees row — keeps the link both ways.
    if need("093_recruitment_applicants"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recruitment_applicants (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                position_id           INTEGER REFERENCES recruitment_positions(id) ON DELETE SET NULL,
                full_name             TEXT    NOT NULL,
                email                 TEXT,
                phone                 TEXT,
                source                TEXT    DEFAULT 'Other',
                expected_salary       REAL,
                offered_salary        REAL,
                status                TEXT    NOT NULL DEFAULT 'Applied',
                rating                INTEGER,
                rejected_reason       TEXT,
                notes                 TEXT,
                assigned_to           INTEGER REFERENCES users(id) ON DELETE SET NULL,
                converted_employee_id INTEGER REFERENCES hr_employees(id) ON DELETE SET NULL,
                applied_at            TEXT    NOT NULL,
                last_status_change    TEXT,
                archived_at           TEXT,
                created_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at            TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_app_position ON recruitment_applicants(position_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_app_status   ON recruitment_applicants(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_app_emp      ON recruitment_applicants(converted_employee_id)")
        done("093_recruitment_applicants")

    # ── 094: recruitment_applicant_status_history ──────────────────────────
    # Every status transition is logged: who changed it, when, from / to, and
    # an optional reason. Append-only audit trail.
    if need("094_recruitment_status_history"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recruitment_status_history (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_id  INTEGER NOT NULL REFERENCES recruitment_applicants(id) ON DELETE CASCADE,
                old_status    TEXT,
                new_status    TEXT NOT NULL,
                note          TEXT,
                changed_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at    TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_sh_app ON recruitment_status_history(applicant_id)")
        done("094_recruitment_status_history")

    # ── 095: recruitment_interviews ────────────────────────────────────────
    # One row per scheduled interview. `interviewer_id` may be NULL when the
    # interviewer is external. `score` is 1–10 (NULL until completed).
    if need("095_recruitment_interviews"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recruitment_interviews (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_id     INTEGER NOT NULL REFERENCES recruitment_applicants(id) ON DELETE CASCADE,
                interview_type   TEXT    NOT NULL DEFAULT 'Phone',
                scheduled_at     TEXT    NOT NULL,
                duration_min     INTEGER DEFAULT 60,
                location         TEXT,
                interviewer_id   INTEGER REFERENCES users(id) ON DELETE SET NULL,
                interviewer_name TEXT,
                status           TEXT    NOT NULL DEFAULT 'Scheduled',
                score            INTEGER,
                decision         TEXT,
                notes            TEXT,
                completed_at     TEXT,
                created_by       INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at       TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_int_app ON recruitment_interviews(applicant_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_int_when ON recruitment_interviews(scheduled_at)")
        done("095_recruitment_interviews")

    # ── 096: recruitment_applicant_files ───────────────────────────────────
    # Applicants attach PDFs (CV, cover letter, portfolio, certificates, etc.)
    # before they become employees. Stored as BLOB inside SQLite, capped to
    # 8MB / file by the router (same policy as hr_employee_files).
    if need("096_recruitment_applicant_files"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recruitment_applicant_files (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_id  INTEGER NOT NULL REFERENCES recruitment_applicants(id) ON DELETE CASCADE,
                kind          TEXT    NOT NULL DEFAULT 'cv',
                filename      TEXT    NOT NULL,
                content_type  TEXT    NOT NULL DEFAULT 'application/pdf',
                size_bytes    INTEGER NOT NULL DEFAULT 0,
                data          BLOB    NOT NULL,
                uploaded_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at    TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recr_af_app ON recruitment_applicant_files(applicant_id)")
        done("096_recruitment_applicant_files")

    # ── 097: hr_contracts ──────────────────────────────────────────────────
    # First-class employment contracts (separate from the contract PDF the user
    # uploads as an attachment). Carries the legal terms of employment so a
    # printable PDF can be generated server-side from structured data:
    #   • contract_type    Permanent | Fixed-term | Probation | Internship | Consultant
    #   • salary_currency  Stored separately so multi-currency installs print correctly.
    #   • benefits         Free-text bullets / JSON-string blob; rendered verbatim on PDF.
    #   • status           Draft → Active → Expired / Terminated
    if need("097_hr_contracts"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_contracts (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id        INTEGER NOT NULL REFERENCES hr_employees(id) ON DELETE CASCADE,
                contract_number    TEXT,
                contract_type      TEXT    NOT NULL DEFAULT 'Permanent',
                status             TEXT    NOT NULL DEFAULT 'Draft',
                start_date         TEXT    NOT NULL,
                end_date           TEXT,
                probation_end_date TEXT,
                job_title          TEXT,
                work_schedule      TEXT,
                weekly_hours       REAL,
                salary             REAL    NOT NULL DEFAULT 0,
                salary_currency    TEXT    DEFAULT 'USD',
                benefits           TEXT,
                terms              TEXT,
                signed_at          TEXT,
                terminated_at      TEXT,
                terminated_reason  TEXT,
                created_by         INTEGER REFERENCES users(id) ON DELETE SET NULL,
                archived_at        TEXT,
                created_at         TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_contracts_emp ON hr_contracts(employee_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_contracts_status ON hr_contracts(status)")
        done("097_hr_contracts")

    # ── 098: payroll line breakdown — tax + NSSF + overtime ────────────────
    # Each payroll line carries the full breakdown so payslip PDFs and Finance
    # reconciliation can show employer cost vs. take-home. Defaults keep
    # existing rows unchanged (all zero). Computed by the payroll engine on
    # line creation / edit.
    add_col("098_payroll_lines_tax",          "hr_payroll_lines", "tax_amount",
            "ALTER TABLE hr_payroll_lines ADD COLUMN tax_amount REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_lines_nssf_emp",     "hr_payroll_lines", "nssf_employee",
            "ALTER TABLE hr_payroll_lines ADD COLUMN nssf_employee REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_lines_nssf_co",      "hr_payroll_lines", "nssf_employer",
            "ALTER TABLE hr_payroll_lines ADD COLUMN nssf_employer REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_lines_ovt_hours",    "hr_payroll_lines", "overtime_hours",
            "ALTER TABLE hr_payroll_lines ADD COLUMN overtime_hours REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_lines_ovt_amount",   "hr_payroll_lines", "overtime_amount",
            "ALTER TABLE hr_payroll_lines ADD COLUMN overtime_amount REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_lines_gross",        "hr_payroll_lines", "gross_total",
            "ALTER TABLE hr_payroll_lines ADD COLUMN gross_total REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_runs_tax",           "hr_payroll_runs",  "total_tax",
            "ALTER TABLE hr_payroll_runs ADD COLUMN total_tax REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_runs_nssf_emp",      "hr_payroll_runs",  "total_nssf_employee",
            "ALTER TABLE hr_payroll_runs ADD COLUMN total_nssf_employee REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_runs_nssf_co",       "hr_payroll_runs",  "total_nssf_employer",
            "ALTER TABLE hr_payroll_runs ADD COLUMN total_nssf_employer REAL NOT NULL DEFAULT 0")
    add_col("098_payroll_runs_overtime",      "hr_payroll_runs",  "total_overtime",
            "ALTER TABLE hr_payroll_runs ADD COLUMN total_overtime REAL NOT NULL DEFAULT 0")

    # ── 099: notifications.deliver_at ──────────────────────────────────────
    # Nullable timestamp that lets a notification be created *now* but only
    # surfaced to the user when the wall-clock catches up. Powers the HR
    # Activities reminder system (e.g. "ping me 15 minutes before") without
    # needing a background scheduler — the list endpoint filters on
    # `deliver_at IS NULL OR deliver_at <= now()`. Existing notifications
    # default to NULL and therefore remain immediately visible.
    add_col("099_notifications_deliver_at", "notifications", "deliver_at",
            "ALTER TABLE notifications ADD COLUMN deliver_at TEXT DEFAULT NULL")

    # ── 100: hr_activities ─────────────────────────────────────────────────
    # A unified log of HR touchpoints — calls, meetings, interviews, emails,
    # notes — owned by a specific HR user and optionally linked to an
    # applicant or an existing employee. Distinct from recruitment_interviews
    # (which stays as-is) because it covers activities that aren't tied to
    # any applicant (1:1s, general meetings, follow-up emails) and the
    # owner-private visibility model differs from the applicant-centric
    # interview record.
    #
    # Reminder model: when an activity is created/edited with a non-zero
    # `reminder_minutes_before`, the router inserts a notification row whose
    # `deliver_at = scheduled_at - reminder_minutes_before`. The notification
    # list endpoint filters on deliver_at so the bell stays quiet until the
    # reminder is due — no scheduler, no daemon.
    if need("100_hr_activities"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_activities (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id                INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                activity_type           TEXT    NOT NULL DEFAULT 'Meeting',
                subject                 TEXT    NOT NULL,
                description             TEXT,
                scheduled_at            TEXT    NOT NULL,
                duration_min            INTEGER NOT NULL DEFAULT 30,
                location                TEXT,
                status                  TEXT    NOT NULL DEFAULT 'Planned',
                applicant_id            INTEGER REFERENCES recruitment_applicants(id) ON DELETE SET NULL,
                employee_id             INTEGER REFERENCES hr_employees(id)           ON DELETE SET NULL,
                reminder_minutes_before INTEGER NOT NULL DEFAULT 15,
                reminder_notif_id       INTEGER REFERENCES notifications(id)          ON DELETE SET NULL,
                completed_at            TEXT,
                completed_notes         TEXT,
                archived_at             TEXT,
                created_at              TEXT    NOT NULL,
                updated_at              TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_activities_owner_sched "
                  "ON hr_activities(owner_id, scheduled_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_activities_applicant "
                  "ON hr_activities(applicant_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_activities_employee "
                  "ON hr_activities(employee_id)")
        done("100_hr_activities")

    # ── 101: recruitment_interviews.hr_activity_id ─────────────────────────
    # Each scheduled interview now mirrors itself as an HR Activity in the
    # interviewer's personal queue so reminders + the daily-touchpoints view
    # both pick it up. The link column lets edits and deletes on the
    # interview keep the mirror row in sync (one-to-one). Existing
    # interviews stay NULL — they pre-date the feature and don't need a
    # retroactive mirror.
    add_col("101_recr_interviews_hr_activity_id", "recruitment_interviews",
            "hr_activity_id",
            "ALTER TABLE recruitment_interviews ADD COLUMN hr_activity_id "
            "INTEGER REFERENCES hr_activities(id) ON DELETE SET NULL")

    # ── 102: recruitment_applicants.accepted_reason ────────────────────────
    # Symmetric to rejected_reason — captures *why* the applicant was hired
    # (strongest portfolio, referral, etc.) so a future hiring retrospective
    # has the rationale next to the outcome. Stored only when the new status
    # is 'Accepted'.
    add_col("102_recr_applicants_accepted_reason", "recruitment_applicants",
            "accepted_reason",
            "ALTER TABLE recruitment_applicants ADD COLUMN accepted_reason TEXT")

    # ── 101: recruitment_offers ────────────────────────────────────────────
    # An "offer letter" / pre-employment draft contract for an applicant who
    # hasn't yet been onboarded. Distinct from hr_contracts (which requires
    # an employee_id and is the *final* contract activated on hire):
    #   * Attached to recruitment_applicants, so it can exist before HR has
    #     created the employee record.
    #   * Holds the Lebanon-aware toggles the print template renders (NSSF,
    #     end-of-service indemnity clause, confidentiality, non-compete).
    #   * Lifecycle: Draft → Sent → Accepted / Declined / Expired. When the
    #     applicant later runs through the Convert flow, the values from an
    #     Accepted offer pre-fill the employee record and an Active row in
    #     hr_contracts is auto-minted to mirror the offer.
    if need("101_recruitment_offers"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS recruitment_offers (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_id             INTEGER NOT NULL REFERENCES recruitment_applicants(id) ON DELETE CASCADE,
                offer_number             TEXT,
                status                   TEXT    NOT NULL DEFAULT 'Draft',
                contract_type            TEXT    NOT NULL DEFAULT 'Permanent',
                job_title                TEXT,
                department_id            INTEGER REFERENCES hr_departments(id) ON DELETE SET NULL,
                start_date               TEXT    NOT NULL,
                end_date                 TEXT,
                probation_months         INTEGER NOT NULL DEFAULT 3,
                probation_end_date       TEXT,
                work_schedule            TEXT,
                weekly_hours             REAL    DEFAULT 48,
                annual_leave_days        INTEGER NOT NULL DEFAULT 15,
                notice_period_days       INTEGER NOT NULL DEFAULT 30,
                salary                   REAL    NOT NULL DEFAULT 0,
                salary_currency          TEXT    NOT NULL DEFAULT 'USD',
                payment_schedule         TEXT    NOT NULL DEFAULT 'Monthly',
                -- Lebanon-aware clause toggles. Default to standard practice
                -- (NSSF registration + EOS indemnity), confidentiality is
                -- common; non-compete is opt-in.
                include_nssf             INTEGER NOT NULL DEFAULT 1,
                include_eos              INTEGER NOT NULL DEFAULT 1,
                include_confidentiality  INTEGER NOT NULL DEFAULT 1,
                include_non_compete      INTEGER NOT NULL DEFAULT 0,
                non_compete_months       INTEGER NOT NULL DEFAULT 6,
                benefits                 TEXT,
                additional_terms         TEXT,
                place_of_work            TEXT,
                sent_at                  TEXT,
                accepted_at              TEXT,
                declined_at              TEXT,
                declined_reason          TEXT,
                expires_at               TEXT,
                created_by               INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at               TEXT    NOT NULL,
                updated_at               TEXT,
                archived_at              TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_recruitment_offers_applicant "
                  "ON recruitment_offers(applicant_id, archived_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_recruitment_offers_status "
                  "ON recruitment_offers(status, archived_at)")
        done("101_recruitment_offers")

    # ── 105: manufacturing work centers + routing + actual-time costing ────
    # Work centers carry hourly rates (labor / machine / overhead) and a power
    # draw (kW) for electricity costing. BOMs gain a routing of operations; each
    # production order snapshots that routing so actual run time can be logged
    # and the conversion cost computed precisely at completion.
    if need("105_mfg_work_centers"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS work_centers (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                code          TEXT    UNIQUE,
                name          TEXT    NOT NULL,
                type          TEXT    NOT NULL DEFAULT 'Machine',
                labor_rate    REAL    NOT NULL DEFAULT 0,   -- per hour
                machine_rate  REAL    NOT NULL DEFAULT 0,   -- per hour (machine depreciation / maintenance)
                overhead_rate REAL    NOT NULL DEFAULT 0,   -- per hour
                power_kw      REAL    NOT NULL DEFAULT 0,   -- machine draw, for electricity costing
                is_active     INTEGER NOT NULL DEFAULT 1,
                notes         TEXT,
                archived_at   TEXT,
                created_at    TEXT    NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS bom_operations (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                bom_id               INTEGER NOT NULL REFERENCES boms(id) ON DELETE CASCADE,
                sequence             INTEGER NOT NULL DEFAULT 1,
                name                 TEXT    NOT NULL,
                work_center_id       INTEGER REFERENCES work_centers(id) ON DELETE SET NULL,
                setup_minutes        REAL    NOT NULL DEFAULT 0,   -- fixed per production run
                run_minutes_per_unit REAL    NOT NULL DEFAULT 0,   -- × output quantity
                notes                TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_bom_operations_bom ON bom_operations(bom_id)")
        c.execute("""
            CREATE TABLE IF NOT EXISTS production_order_operations (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                production_order_id INTEGER NOT NULL REFERENCES production_orders(id) ON DELETE CASCADE,
                sequence            INTEGER NOT NULL DEFAULT 1,
                name                TEXT    NOT NULL,
                work_center_id      INTEGER REFERENCES work_centers(id) ON DELETE SET NULL,
                work_center_name    TEXT,
                planned_minutes     REAL    NOT NULL DEFAULT 0,
                actual_minutes      REAL,
                status              TEXT    NOT NULL DEFAULT 'Pending',
                -- rate snapshot frozen at completion
                labor_rate          REAL    NOT NULL DEFAULT 0,
                machine_rate        REAL    NOT NULL DEFAULT 0,
                overhead_rate       REAL    NOT NULL DEFAULT 0,
                power_kw            REAL    NOT NULL DEFAULT 0,
                electricity_tariff  REAL    NOT NULL DEFAULT 0,
                -- computed cost breakdown
                labor_cost          REAL    NOT NULL DEFAULT 0,
                machine_cost        REAL    NOT NULL DEFAULT 0,
                electricity_cost    REAL    NOT NULL DEFAULT 0,
                overhead_cost       REAL    NOT NULL DEFAULT 0,
                operation_cost      REAL    NOT NULL DEFAULT 0,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_po_operations_order "
                  "ON production_order_operations(production_order_id)")
        # Conversion-cost breakdown columns on the order header.
        if "production_orders" in all_tables():
            _poc = cols("production_orders")
            if "machine_cost" not in _poc:
                c.execute("ALTER TABLE production_orders ADD COLUMN machine_cost REAL NOT NULL DEFAULT 0")
            if "electricity_cost" not in _poc:
                c.execute("ALTER TABLE production_orders ADD COLUMN electricity_cost REAL NOT NULL DEFAULT 0")
        done("105_mfg_work_centers")

    # ── 106: manufacturing quality control + quarantine ───────────────────
    # qc_required BOMs route their finished goods into a non-sellable
    # quarantine bucket at completion; an inspection record (with defect lines)
    # then releases the passed quantity to sellable stock, scraps rejects, and
    # can spawn a linked rework order.
    if need("106_mfg_qc"):
        if "boms" in all_tables() and "qc_required" not in cols("boms"):
            c.execute("ALTER TABLE boms ADD COLUMN qc_required INTEGER NOT NULL DEFAULT 0")
        if "production_orders" in all_tables():
            _poc = cols("production_orders")
            if "qc_required" not in _poc:
                c.execute("ALTER TABLE production_orders ADD COLUMN qc_required INTEGER NOT NULL DEFAULT 0")
            if "rework_of_order_id" not in _poc:
                c.execute("ALTER TABLE production_orders ADD COLUMN rework_of_order_id INTEGER")
        if "inventory" in all_tables() and "quarantine_quantity" not in cols("inventory"):
            c.execute("ALTER TABLE inventory ADD COLUMN quarantine_quantity REAL NOT NULL DEFAULT 0")
        c.execute("""
            CREATE TABLE IF NOT EXISTS production_qc (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                production_order_id INTEGER NOT NULL REFERENCES production_orders(id) ON DELETE CASCADE,
                output_inventory_id INTEGER NOT NULL REFERENCES inventory(id),
                quantity            REAL    NOT NULL DEFAULT 0,   -- units under inspection (quarantined)
                unit_cost           REAL    NOT NULL DEFAULT 0,
                passed_qty          REAL    NOT NULL DEFAULT 0,
                rejected_qty        REAL    NOT NULL DEFAULT 0,
                rework_qty          REAL    NOT NULL DEFAULT 0,
                scrap_cost          REAL    NOT NULL DEFAULT 0,
                status              TEXT    NOT NULL DEFAULT 'Pending',  -- Pending/Passed/Failed/Partial
                notes               TEXT,
                inspector_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
                inspected_at        TEXT,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_production_qc_order  ON production_qc(production_order_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_production_qc_status ON production_qc(status)")
        c.execute("""
            CREATE TABLE IF NOT EXISTS production_qc_defects (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                qc_id    INTEGER NOT NULL REFERENCES production_qc(id) ON DELETE CASCADE,
                reason   TEXT    NOT NULL,
                quantity REAL    NOT NULL DEFAULT 0,
                notes    TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_production_qc_defects_qc ON production_qc_defects(qc_id)")
        done("106_mfg_qc")

    # ── 107: batch/lot tracking + traceability ─────────────────────────────
    # Per-item opt-in (inventory.lot_tracked). Lot-tracked items carry physical
    # lots with manufacture/expiry dates; stock-OUT consumes them First-Expired-
    # First-Out and records consumption for full forward/backward traceability.
    if need("107_inventory_lots"):
        if "inventory" in all_tables():
            _ic = cols("inventory")
            if "lot_tracked" not in _ic:
                c.execute("ALTER TABLE inventory ADD COLUMN lot_tracked INTEGER NOT NULL DEFAULT 0")
            if "shelf_life_days" not in _ic:
                c.execute("ALTER TABLE inventory ADD COLUMN shelf_life_days INTEGER")
        c.execute("""
            CREATE TABLE IF NOT EXISTS inventory_lots (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                inventory_id       INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
                lot_number         TEXT,
                quantity_remaining REAL    NOT NULL DEFAULT 0,
                original_quantity  REAL    NOT NULL DEFAULT 0,
                unit_cost          REAL    NOT NULL DEFAULT 0,
                manufacture_date   TEXT,
                expiry_date        TEXT,
                source_type        TEXT,                       -- purchase/production/opening/adjustment
                source_ref         TEXT,
                status             TEXT    NOT NULL DEFAULT 'active',  -- active/consumed
                created_at         TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_lots_item   ON inventory_lots(inventory_id, status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_lots_expiry ON inventory_lots(expiry_date)")
        # Each draw from a lot — drives forward (where did this lot go) and, via
        # production_order_id + output_lot_id, backward (what fed this lot) trace.
        c.execute("""
            CREATE TABLE IF NOT EXISTS lot_consumption (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                lot_id              INTEGER NOT NULL REFERENCES inventory_lots(id) ON DELETE CASCADE,
                inventory_id        INTEGER NOT NULL REFERENCES inventory(id),
                quantity            REAL    NOT NULL DEFAULT 0,
                unit_cost           REAL    NOT NULL DEFAULT 0,
                source_type         TEXT,                       -- sale/project/production/adjustment
                source_ref          TEXT,
                production_order_id INTEGER REFERENCES production_orders(id) ON DELETE SET NULL,
                output_lot_id       INTEGER REFERENCES inventory_lots(id) ON DELETE SET NULL,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_lotcons_lot    ON lot_consumption(lot_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_lotcons_order  ON lot_consumption(production_order_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_lotcons_output ON lot_consumption(output_lot_id)")
        done("107_inventory_lots")

    # ── 108: production scheduling, priority & partial completion ──────────
    if need("108_mfg_scheduling"):
        if "production_orders" in all_tables():
            _poc = cols("production_orders")
            for _col, _sql in (
                ("priority",           "ALTER TABLE production_orders ADD COLUMN priority TEXT NOT NULL DEFAULT 'Normal'"),
                ("planned_start_date", "ALTER TABLE production_orders ADD COLUMN planned_start_date TEXT"),
                ("due_date",           "ALTER TABLE production_orders ADD COLUMN due_date TEXT"),
                # Cumulative quantity produced across partial completion runs.
                ("quantity_completed", "ALTER TABLE production_orders ADD COLUMN quantity_completed REAL NOT NULL DEFAULT 0"),
            ):
                if _col not in _poc:
                    c.execute(_sql)
        c.execute("CREATE INDEX IF NOT EXISTS idx_production_orders_due "
                  "ON production_orders(due_date)")
        done("108_mfg_scheduling")

    # ── 109: resource-based overhead costing (SME model) ──────────────────
    # Replaces the work-center/routing approach: a reusable list of resources
    # (Labor, Electricity, CNC, Oven, …) each with a per-hour rate. A BOM assigns
    # resources (from the list or inline); production cost = Σ(rates) × actual
    # production hours. No work centers, capacity planning, or scheduling.
    if need("109_mfg_resources"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS manufacturing_resources (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                cost_type   TEXT    NOT NULL DEFAULT 'per_hour',
                hourly_rate REAL    NOT NULL DEFAULT 0,
                is_active   INTEGER NOT NULL DEFAULT 1,
                notes       TEXT,
                archived_at TEXT,
                created_at  TEXT    NOT NULL
            )
        """)
        # Resources assigned to a BOM. resource_id links the master list (its
        # name + rate are snapshotted); a NULL resource_id is an inline resource.
        c.execute("""
            CREATE TABLE IF NOT EXISTS bom_resources (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                bom_id      INTEGER NOT NULL REFERENCES boms(id) ON DELETE CASCADE,
                resource_id INTEGER REFERENCES manufacturing_resources(id) ON DELETE SET NULL,
                name        TEXT    NOT NULL,
                hourly_rate REAL    NOT NULL DEFAULT 0
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_bom_resources_bom ON bom_resources(bom_id)")
        # Per-order snapshot; hours + cost are filled in at completion.
        c.execute("""
            CREATE TABLE IF NOT EXISTS production_order_resources (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                production_order_id INTEGER NOT NULL REFERENCES production_orders(id) ON DELETE CASCADE,
                resource_id         INTEGER REFERENCES manufacturing_resources(id) ON DELETE SET NULL,
                name                TEXT    NOT NULL,
                hourly_rate         REAL    NOT NULL DEFAULT 0,
                hours               REAL    NOT NULL DEFAULT 0,
                cost                REAL    NOT NULL DEFAULT 0,
                created_at          TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_po_resources_order "
                  "ON production_order_resources(production_order_id)")
        # Standard production time (hours per batch) on the BOM — drives the
        # estimated conversion cost + variance. Actual hours captured per order.
        if "boms" in all_tables() and "standard_hours" not in cols("boms"):
            c.execute("ALTER TABLE boms ADD COLUMN standard_hours REAL NOT NULL DEFAULT 0")
        if "production_orders" in all_tables() and "production_hours" not in cols("production_orders"):
            c.execute("ALTER TABLE production_orders ADD COLUMN production_hours REAL NOT NULL DEFAULT 0")
        done("109_mfg_resources")

    # ── 110: financial-year closing ────────────────────────────────────────
    # A closed year locks all dated-in-year modifications (via the shared
    # period-lock guard) and snapshots its P&L + the year-end closing entry.
    if need("110_fiscal_years"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS fiscal_years (
                year             INTEGER PRIMARY KEY,
                status           TEXT    NOT NULL DEFAULT 'open',
                total_income     REAL    NOT NULL DEFAULT 0,
                total_expense    REAL    NOT NULL DEFAULT 0,
                net_income       REAL    NOT NULL DEFAULT 0,
                closing_entry_id INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
                closed_at        TEXT,
                closed_by        INTEGER REFERENCES users(id) ON DELETE SET NULL,
                notes            TEXT
            )
        """)
        done("110_fiscal_years")

    # ── 102: inventory cost layers (FIFO / LIFO costing) ───────────────────
    # Each row is a surviving "lot" of stock at a known unit cost. Only
    # populated/consumed when inventory_costing_method is fifo or lifo; under
    # the default weighted_avg the table stays empty and costing is unchanged.
    if need("102_inventory_cost_layers"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS inventory_cost_layers (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                inventory_id  INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
                qty_remaining REAL    NOT NULL,
                unit_cost     REAL    NOT NULL DEFAULT 0,
                source_type   TEXT,
                source_ref    TEXT,
                created_at    TEXT    NOT NULL
            )
        """)
        # FIFO/LIFO ordering and per-item lookups both ride this index.
        c.execute("CREATE INDEX IF NOT EXISTS idx_cost_layers_item "
                  "ON inventory_cost_layers(inventory_id, created_at, id)")
        done("102_inventory_cost_layers")

    # ── 104: double-entry accounting (Chart of Accounts + Journal) ─────────
    # A real general ledger sitting alongside the existing cash-basis finance
    # views. Journal entries are auto-posted from business events (invoice
    # payment, expense, payroll, depreciation, purchase) so the Income
    # Statement reconciles with the Finance dashboard, plus manual entries.
    if need("104_accounting"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS chart_of_accounts (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                code           TEXT    UNIQUE NOT NULL,
                name           TEXT    NOT NULL,
                type           TEXT    NOT NULL,   -- Asset/Liability/Equity/Income/Expense
                subtype        TEXT,
                normal_balance TEXT    NOT NULL,   -- 'debit' or 'credit'
                parent_code    TEXT,
                is_system      INTEGER NOT NULL DEFAULT 0,
                is_active      INTEGER NOT NULL DEFAULT 1,
                description    TEXT,
                created_at     TEXT    NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS journal_entries (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_number TEXT,
                entry_date   TEXT    NOT NULL,
                memo         TEXT,
                source_type  TEXT,    -- manual/invoice_payment/expense/payroll/depreciation/purchase/reversal
                source_id    INTEGER,
                status       TEXT    NOT NULL DEFAULT 'posted',  -- draft/posted/reversed
                reverses_id  INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
                reversed_by  INTEGER REFERENCES journal_entries(id) ON DELETE SET NULL,
                total_debit  REAL    NOT NULL DEFAULT 0,
                total_credit REAL    NOT NULL DEFAULT 0,
                created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at   TEXT    NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS journal_entry_lines (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                journal_entry_id INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
                account_id       INTEGER NOT NULL REFERENCES chart_of_accounts(id),
                debit            REAL NOT NULL DEFAULT 0,
                credit           REAL NOT NULL DEFAULT 0,
                memo             TEXT,
                line_no          INTEGER
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_je_date   ON journal_entries(entry_date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_je_source ON journal_entries(source_type, source_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_jel_entry ON journal_entry_lines(journal_entry_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_jel_acct  ON journal_entry_lines(account_id)")

        # Seed a sensible default Chart of Accounts. (code, name, type, normal, subtype)
        _seed_accounts = [
            ("1000", "Cash & Bank",              "Asset",     "debit",  "Current Asset"),
            ("1100", "Accounts Receivable",      "Asset",     "debit",  "Current Asset"),
            ("1200", "Inventory",                "Asset",     "debit",  "Current Asset"),
            ("1250", "Advances to Suppliers",    "Asset",     "debit",  "Current Asset"),
            ("1260", "Advances to Employees",    "Asset",     "debit",  "Current Asset"),
            ("1300", "Prepaid Expenses",         "Asset",     "debit",  "Current Asset"),
            ("1500", "Fixed Assets",             "Asset",     "debit",  "Non-Current Asset"),
            ("1510", "Accumulated Depreciation", "Asset",     "credit", "Contra Asset"),
            ("2000", "Accounts Payable",         "Liability", "credit", "Current Liability"),
            ("2100", "VAT Payable",              "Liability", "credit", "Current Liability"),
            ("2200", "Payroll Liabilities",      "Liability", "credit", "Current Liability"),
            ("2400", "Deferred Revenue",          "Liability", "credit", "Current Liability"),
            ("3000", "Owner's Equity",           "Equity",    "credit", "Equity"),
            ("3900", "Retained Earnings",        "Equity",    "credit", "Equity"),
            ("4000", "Sales Revenue",            "Income",    "credit", "Operating Income"),
            ("4900", "Other Income",             "Income",    "credit", "Other Income"),
            ("5000", "Cost of Goods Sold",       "Expense",   "debit",  "Cost of Sales"),
            ("6000", "Salaries & Wages",         "Expense",   "debit",  "Operating Expense"),
            ("6100", "Rent",                     "Expense",   "debit",  "Operating Expense"),
            ("6200", "Utilities",                "Expense",   "debit",  "Operating Expense"),
            ("6300", "Depreciation Expense",     "Expense",   "debit",  "Operating Expense"),
            ("6400", "Materials",                "Expense",   "debit",  "Operating Expense"),
            ("6500", "Labour",                   "Expense",   "debit",  "Operating Expense"),
            ("6600", "Equipment",                "Expense",   "debit",  "Operating Expense"),
            ("6700", "Transport",                "Expense",   "debit",  "Operating Expense"),
            ("6800", "Subcontractor",            "Expense",   "debit",  "Operating Expense"),
            ("6850", "Insurance",                "Expense",   "debit",  "Operating Expense"),
            ("6860", "Subscriptions",            "Expense",   "debit",  "Operating Expense"),
            ("6870", "Permits & Fees",           "Expense",   "debit",  "Operating Expense"),
            ("6900", "General & Other Expense",  "Expense",   "debit",  "Operating Expense"),
        ]
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        for code, name, typ, normal, subtype in _seed_accounts:
            c.execute(
                "INSERT OR IGNORE INTO chart_of_accounts "
                "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
                "VALUES (?,?,?,?,?,1,1,?)",
                (code, name, typ, subtype, normal, _ts),
            )
        done("104_accounting")

    # ── 120: multi-currency chart-of-accounts additions ────────────────────
    # Four accounts the original CoA was missing, required by IAS 21 (foreign
    # currency monetary items) and standard cash controls:
    #   1010  Cash — LBP             LBP cash holdings, distinct from USD bank
    #   4910  Foreign Exchange Gain
    #   6910  Cash Short & Over      over/short on till close
    #   6920  Foreign Exchange Loss
    # MUST run AFTER 104_accounting because that's where chart_of_accounts is
    # created. INSERT OR IGNORE makes it idempotent for already-installed DBs.
    if need("120_multi_currency_accounts"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        for code, name, typ, normal, subtype in [
            ("1010", "Cash — LBP",             "Asset",     "debit",  "Current Asset"),
            ("4910", "Foreign Exchange Gain",  "Income",    "credit", "Other Income"),
            ("6910", "Cash Short & Over",      "Expense",   "debit",  "Operating Expense"),
            ("6920", "Foreign Exchange Loss",  "Expense",   "debit",  "Other Expense"),
        ]:
            c.execute(
                "INSERT OR IGNORE INTO chart_of_accounts "
                "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
                "VALUES (?,?,?,?,?,1,1,?)",
                (code, name, typ, subtype, normal, _ts),
            )
        done("120_multi_currency_accounts")

    # ── 121: payroll line currency (F-6 audit fix) ──────────────────────────
    # `hr_contracts` carries `salary_currency` but `hr_payroll_lines` did not,
    # so the mark-paid handler posted every line as USD regardless of the
    # underlying contract — an 89,000× mis-statement for any LBP salary.
    # Adding the column lets us snapshot the per-line currency at run-creation
    # time and convert correctly to USD when posting to the GL. Existing
    # payroll lines default to 'USD' (matches current 100%-USD data).
    if need("121_payroll_line_currency"):
        try:
            c.execute(
                "ALTER TABLE hr_payroll_lines ADD COLUMN salary_currency TEXT NOT NULL DEFAULT 'USD'"
            )
        except Exception:
            pass    # column already exists on a partial earlier run
        done("121_payroll_line_currency")

    # ── 122: multi-warehouse foundation ─────────────────────────────────────
    # Adds warehouses as an inventory dimension (NOT an accounting entity).
    # Design decisions (per design proposal):
    #   * One company-wide Inventory GL account (1200) — transfers never post.
    #   * `inventory.quantity` stays the maintained company-wide total so every
    #     existing query keeps working. `inventory_stock` carries the per-
    #     warehouse breakdown.
    #   * Lots and cost layers stay company-wide for v1 — per the explicit
    #     "postpone warehouse-specific valuation" decision.
    #   * Row-level RBAC: zero rows in `user_warehouse_access` for a user
    #     means access to all warehouses (admin-friendly default). Any rows
    #     restrict access to that explicit allow-list.
    #   * Backfill seeds one default 'MAIN' warehouse, places all existing
    #     stock there, and stamps historical movements and module records with
    #     it — every existing install behaves identically after this migration.
    if need("122_warehouses"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS warehouses (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                code           TEXT    UNIQUE NOT NULL,
                name           TEXT    NOT NULL,
                type           TEXT    NOT NULL DEFAULT 'Main',
                                       -- 'Main' | 'Branch' | 'Production'
                                       -- | 'Damaged' | 'Transit' | 'Returns'
                address        TEXT,
                manager_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
                is_active      INTEGER NOT NULL DEFAULT 1,
                is_default     INTEGER NOT NULL DEFAULT 0,
                notes          TEXT,
                archived_at    TEXT,
                archive_reason TEXT,
                created_at     TEXT    NOT NULL
            )
        """)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_warehouses_one_default "
                  "ON warehouses(is_default) WHERE is_default=1")

        # Per-warehouse stock balances. `inventory.quantity` stays the SUM of
        # `inventory_stock.quantity` rows for that item (maintained on every
        # write so legacy SELECTs keep working).
        c.execute("""
            CREATE TABLE IF NOT EXISTS inventory_stock (
                inventory_id        INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
                warehouse_id        INTEGER NOT NULL REFERENCES warehouses(id),
                quantity            REAL    NOT NULL DEFAULT 0,
                reserved_quantity   REAL    NOT NULL DEFAULT 0,
                quarantine_quantity REAL    NOT NULL DEFAULT 0,
                PRIMARY KEY (inventory_id, warehouse_id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_inv_stock_warehouse "
                  "ON inventory_stock(warehouse_id)")

        # Row-level access list. Zero rows for a user = access to all
        # warehouses (the safe default for existing installs).
        c.execute("""
            CREATE TABLE IF NOT EXISTS user_warehouse_access (
                user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                warehouse_id INTEGER NOT NULL REFERENCES warehouses(id) ON DELETE CASCADE,
                granted_at   TEXT    NOT NULL,
                granted_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
                PRIMARY KEY (user_id, warehouse_id)
            )
        """)

        # Stock transfers — explicit workflow with audit trail.
        c.execute("""
            CREATE TABLE IF NOT EXISTS stock_transfers (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                transfer_number   TEXT    UNIQUE NOT NULL,
                from_warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
                to_warehouse_id   INTEGER NOT NULL REFERENCES warehouses(id),
                status            TEXT    NOT NULL DEFAULT 'Draft',
                                          -- Draft | In Transit | Completed | Cancelled
                notes             TEXT,
                created_by        INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at        TEXT    NOT NULL,
                dispatched_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
                dispatched_at     TEXT,
                received_by       INTEGER REFERENCES users(id) ON DELETE SET NULL,
                received_at       TEXT,
                cancelled_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
                cancelled_at      TEXT,
                cancel_reason     TEXT,
                CHECK (from_warehouse_id <> to_warehouse_id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_transfers_status "
                  "ON stock_transfers(status, created_at)")
        c.execute("""
            CREATE TABLE IF NOT EXISTS stock_transfer_items (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                transfer_id       INTEGER NOT NULL REFERENCES stock_transfers(id) ON DELETE CASCADE,
                inventory_id      INTEGER NOT NULL REFERENCES inventory(id),
                quantity          REAL    NOT NULL,
                received_quantity REAL,
                note              TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_transfer_items_transfer "
                  "ON stock_transfer_items(transfer_id)")

        # Adding the per-module location dimension. SQLite ALTER TABLE
        # rejects adding a column twice — wrap each in try/except so re-runs
        # don't fail.
        for ddl in (
            "ALTER TABLE users             ADD COLUMN default_warehouse_id INTEGER REFERENCES warehouses(id)",
            "ALTER TABLE stock_movements   ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)",
            "ALTER TABLE purchases         ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)",
            "ALTER TABLE pos_sessions      ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)",
            "ALTER TABLE production_orders ADD COLUMN warehouse_id INTEGER REFERENCES warehouses(id)",
        ):
            try:
                c.execute(ddl)
            except Exception:
                pass

        # ── Seed the default warehouse + backfill ─────────────────────────
        # Exactly one warehouse is required for the system to function (every
        # stock-touching operation defaults to it). Seed it before any
        # backfill so the FK relationships are satisfiable.
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO warehouses "
            "(code, name, type, is_active, is_default, notes, created_at) "
            "VALUES ('MAIN', 'Main Warehouse', 'Main', 1, 1, "
            " 'Default warehouse, auto-created during multi-warehouse migration.', ?)",
            (_ts,),
        )
        main_id = c.execute(
            "SELECT id FROM warehouses WHERE code='MAIN'"
        ).fetchone()[0]

        # Backfill: every existing item's stock lives in MAIN
        c.execute("""
            INSERT OR IGNORE INTO inventory_stock
                (inventory_id, warehouse_id, quantity, reserved_quantity, quarantine_quantity)
            SELECT id, ?,
                   COALESCE(quantity, 0),
                   COALESCE(reserved_quantity, 0),
                   COALESCE(quarantine_quantity, 0)
            FROM inventory
        """, (main_id,))

        # Stamp historical movements + module records with MAIN so every
        # row has a warehouse and we can drop NULLs from analytics.
        for sql in (
            "UPDATE stock_movements   SET warehouse_id = ? WHERE warehouse_id IS NULL",
            "UPDATE purchases         SET warehouse_id = ? WHERE warehouse_id IS NULL",
            "UPDATE pos_sessions      SET warehouse_id = ? WHERE warehouse_id IS NULL",
            "UPDATE production_orders SET warehouse_id = ? WHERE warehouse_id IS NULL",
        ):
            c.execute(sql, (main_id,))

        done("122_warehouses")

    # ── 123: per-line discount on quotation_items ──────────────────────────
    # invoice_items and pos_sale_items already carry a `discount` column from
    # earlier migrations; quotation_items did not. Adding it here closes the
    # last gap so the Settings → "Enable per-line discounts" toggle has a
    # column to drive in every customer-facing document type.
    add_col(
        "123_quotation_items_discount",
        "quotation_items",
        "discount",
        "ALTER TABLE quotation_items ADD COLUMN discount REAL NOT NULL DEFAULT 0",
    )

    # ── 103: generic attachments (files on any business entity) ────────────
    # One table backs file attachments for every module (invoices, purchases,
    # projects, expenses, assets, suppliers, clients, quotations, inventory).
    # Files are stored as BLOBs — no filesystem path, hence no path-traversal
    # surface — mirroring hr_employee_files / recruitment_applicant_files.
    if need("103_attachments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS attachments (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type      TEXT    NOT NULL,
                entity_id        INTEGER NOT NULL,
                filename         TEXT    NOT NULL,
                content_type     TEXT    NOT NULL,
                size_bytes       INTEGER NOT NULL,
                data             BLOB    NOT NULL,
                uploaded_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
                uploaded_by_name TEXT,
                created_at       TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_attachments_entity "
                  "ON attachments(entity_type, entity_id, created_at)")
        done("103_attachments")

    # ── 124: attachment object-storage backend (Phase 3) ──────────────────
    # `storage_backend` says where the bytes live: 'db' (the BLOB column, the
    # default — unchanged behavior) or 's3' (an S3/R2 object keyed by
    # `storage_key`). For 's3' rows the BLOB is left empty. Adding columns only
    # (no table rebuild) keeps this migration cheap and reversible.
    if need("124_attachment_storage"):
        if "attachments" in all_tables():
            ac = cols("attachments")
            if "storage_backend" not in ac:
                c.execute("ALTER TABLE attachments ADD COLUMN storage_backend "
                          "TEXT NOT NULL DEFAULT 'db'")
            if "storage_key" not in ac:
                c.execute("ALTER TABLE attachments ADD COLUMN storage_key TEXT")
        done("124_attachment_storage")

    # ── 125: object-storage backend for HR / recruitment files (Phase 3) ──
    # Same additive treatment as attachments (124) for the two other BLOB tables.
    if need("125_hr_recruitment_file_storage"):
        for _tbl in ("hr_employee_files", "recruitment_applicant_files"):
            if _tbl in all_tables():
                _fc = cols(_tbl)
                if "storage_backend" not in _fc:
                    c.execute(f"ALTER TABLE {_tbl} ADD COLUMN storage_backend "
                              "TEXT NOT NULL DEFAULT 'db'")
                if "storage_key" not in _fc:
                    c.execute(f"ALTER TABLE {_tbl} ADD COLUMN storage_key TEXT")
        done("125_hr_recruitment_file_storage")

    # ── 091: backfill hire-row per existing employee ───────────────────────
    # Every employee already in the system gets a synthetic 'hire' row so the
    # timeline view isn't blank on existing data. Idempotent: only inserts when
    # the employee has zero history rows yet.
    if need("091_backfill_employment_changes"):
        now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        rows = c.execute(
            "SELECT id, hire_date, salary, job_title, department_id, manager_id, created_at "
            "FROM hr_employees"
        ).fetchall()
        # Cursor here uses tuple rows (no row_factory). Index by position.
        for emp_id, hire_date, salary, job_title, dept_id, mgr_id, created_at in rows:
            existing = c.execute(
                "SELECT 1 FROM hr_employment_changes WHERE employee_id=? LIMIT 1",
                (emp_id,),
            ).fetchone()
            if existing:
                continue
            eff = (hire_date or created_at or now)[:10]
            c.execute(
                """INSERT INTO hr_employment_changes
                   (employee_id, effective_date, change_type,
                    old_salary, new_salary, old_title, new_title,
                    old_department_id, new_department_id,
                    old_manager_id, new_manager_id,
                    reason, created_at)
                   VALUES (?, ?, 'hire', NULL, ?, NULL, ?, NULL, ?, NULL, ?, ?, ?)""",
                (emp_id, eff,
                 salary or 0, job_title, dept_id, mgr_id,
                 "Backfilled hire record (existing employee)", now),
            )
        done("091_backfill_employment_changes")

    # ── 126: employee daily attendance (Phase 1) ───────────────────────────
    # One row per employee per day. status ∈ Present/Absent/Late/Half-day/Leave.
    # `hours` optional (for sites that track time). UNIQUE(employee_id, date)
    # makes the upsert idempotent.
    if need("126_hr_attendance"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_attendance (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER NOT NULL REFERENCES hr_employees(id),
                date        TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'Present',
                hours       REAL,
                note        TEXT,
                created_at  TEXT,
                updated_at  TEXT,
                UNIQUE(employee_id, date)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_attendance_date ON hr_attendance(date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_hr_attendance_emp  ON hr_attendance(employee_id)")
        done("126_hr_attendance")

    # ── 127: quotation void/unvoid ──────────────────────────────────────────
    # Quotations move from a one-way 'Cancelled' status to a reversible
    # Void/Unvoid pair (matching invoices). `void_prev_status` remembers the
    # status the quotation had when it was voided so Unvoid can restore it
    # exactly (Draft stays Draft, Sent stays Sent, ...).
    if need("127_quotation_void"):
        c.execute("ALTER TABLE quotations ADD COLUMN void_prev_status TEXT")
        done("127_quotation_void")

    # ── 128: project void/unvoid ────────────────────────────────────────────
    # Same reversible Void/Unvoid pair as quotations (127): void_prev_status
    # remembers the status at void time so Unvoid restores it exactly.
    if need("128_project_void"):
        c.execute("ALTER TABLE projects ADD COLUMN void_prev_status TEXT")
        done("128_project_void")

    # ── 129: invoice approval gate ──────────────────────────────────────────
    # Invoices have no stored status column — payment status is *derived* from
    # amount/paid/voided_at — so an approval gate needs its own field. NULL means
    # "no approval required / cleared"; 'Pending Approval' parks a freshly-created
    # invoice until a policy clears it; resolution writes 'Approved' / 'Rejected'.
    add_col("129_invoice_approval_status", "invoices", "approval_status",
            "ALTER TABLE invoices ADD COLUMN approval_status TEXT")

    # ── 130: branch dimension (branch == warehouse/location) ────────────────
    # Multi-branch support reuses the existing `warehouses` table as the branch
    # entity (type='Branch'); there is no separate branches table. Operational
    # tables that previously had no location link gain a nullable `branch_id`
    # FK → warehouses(id). Stock-bearing tables (purchases, pos_sessions,
    # production_orders, stock_movements) already carry warehouse_id and are
    # left untouched. Every existing row is backfilled to the default warehouse
    # so single-branch installs behave exactly as before this migration.
    add_col("130a_warehouse_phone", "warehouses", "phone",
            "ALTER TABLE warehouses ADD COLUMN phone TEXT")
    add_col("130b_expenses_branch", "expenses", "branch_id",
            "ALTER TABLE expenses ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    add_col("130c_invoices_branch", "invoices", "branch_id",
            "ALTER TABLE invoices ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    add_col("130d_quotations_branch", "quotations", "branch_id",
            "ALTER TABLE quotations ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    add_col("130e_cash_drawers_branch", "cash_drawers", "branch_id",
            "ALTER TABLE cash_drawers ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    add_col("130f_hr_employees_branch", "hr_employees", "branch_id",
            "ALTER TABLE hr_employees ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")

    _BRANCH_TABLES = ("expenses", "invoices", "quotations", "cash_drawers", "hr_employees")
    if need("130g_branch_backfill"):
        drow = c.execute(
            "SELECT id FROM warehouses WHERE is_default=1 LIMIT 1"
        ).fetchone()
        if drow:
            did = drow[0]
            for tbl in _BRANCH_TABLES:
                if tbl in all_tables() and "branch_id" in cols(tbl):
                    c.execute(
                        f"UPDATE {tbl} SET branch_id=? WHERE branch_id IS NULL",
                        (did,),
                    )
        done("130g_branch_backfill")
    if need("130h_branch_indexes"):
        for tbl in _BRANCH_TABLES:
            if tbl in all_tables() and "branch_id" in cols(tbl):
                c.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{tbl}_branch ON {tbl}(branch_id)"
                )
        done("130h_branch_indexes")

    # ── 131: branch hierarchy — per-user home branch + GL branch tag ────────
    # Each user gets a single HOME branch (users.branch_id) that is the
    # authoritative visibility boundary: a non-admin user sees only their home
    # branch; the Business Owner (admin-tier) and superadmin stay global. Every
    # existing user is backfilled to the default branch so nobody loses access or
    # sees an empty screen on upgrade (with one branch, behaviour is unchanged).
    # Journal entries also gain a branch_id so the GL can be made branch-aware
    # without a painful backfill later.
    add_col("131a_users_branch", "users", "branch_id",
            "ALTER TABLE users ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    add_col("131b_journal_branch", "journal_entries", "branch_id",
            "ALTER TABLE journal_entries ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    if need("131c_branch_hierarchy_backfill"):
        drow = c.execute(
            "SELECT id FROM warehouses WHERE is_default=1 LIMIT 1"
        ).fetchone()
        if drow:
            did = drow[0]
            if "users" in all_tables() and "branch_id" in cols("users"):
                c.execute("UPDATE users SET branch_id=? WHERE branch_id IS NULL", (did,))
            if "journal_entries" in all_tables() and "branch_id" in cols("journal_entries"):
                c.execute("UPDATE journal_entries SET branch_id=? WHERE branch_id IS NULL", (did,))
        c.execute("CREATE INDEX IF NOT EXISTS idx_users_branch ON users(branch_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_journal_entries_branch ON journal_entries(branch_id)")
        done("131c_branch_hierarchy_backfill")

    # ── 132: branch-scope recruitment (positions + applicants) ──────────────
    # Each branch hires its own people, so recruitment is branch-specific like
    # the other operational modules (it was previously global). Backfill to the
    # default branch so existing pipelines stay visible.
    add_col("132a_positions_branch", "recruitment_positions", "branch_id",
            "ALTER TABLE recruitment_positions ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    add_col("132b_applicants_branch", "recruitment_applicants", "branch_id",
            "ALTER TABLE recruitment_applicants ADD COLUMN branch_id INTEGER REFERENCES warehouses(id)")
    if need("132c_recruitment_branch_backfill"):
        drow = c.execute("SELECT id FROM warehouses WHERE is_default=1 LIMIT 1").fetchone()
        if drow:
            did = drow[0]
            for tbl in ("recruitment_positions", "recruitment_applicants"):
                if tbl in all_tables() and "branch_id" in cols(tbl):
                    c.execute(f"UPDATE {tbl} SET branch_id=? WHERE branch_id IS NULL", (did,))
                    c.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_branch ON {tbl}(branch_id)")
        done("132c_recruitment_branch_backfill")

    # ── 133: per-item currency for sale price + supplier cost ───────────────
    # Sale price may be quoted natively in LBP (it floats — converted to USD at
    # sale time). Supplier cost may be typed in LBP but is locked to USD at
    # receive time (inventory is carried at historical USD cost). Defaults keep
    # every existing item/PO behaving exactly as before (USD).
    add_col("133a_inventory_price_currency", "inventory", "price_currency",
            "ALTER TABLE inventory ADD COLUMN price_currency TEXT DEFAULT 'USD'")
    add_col("133b_purchases_cost_currency", "purchases", "cost_currency",
            "ALTER TABLE purchases ADD COLUMN cost_currency TEXT DEFAULT 'USD'")
    add_col("133c_purchases_cost_rate", "purchases", "cost_exchange_rate",
            "ALTER TABLE purchases ADD COLUMN cost_exchange_rate REAL")

    # ── 134: product variants + attributes (multi-vertical inventory) ───────
    # `inventory` stays the SKU/variant level (all existing FKs — line items,
    # lots, stock, COGS, BOM — keep pointing at it). A parent `products` row
    # groups variants; `product_id IS NULL` means a standalone simple item, so
    # every pre-existing item is unaffected. Attribute defs describe which
    # fields a category/business uses; item/product_attributes hold the values.
    if need("134a_products"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                name         TEXT NOT NULL,
                category     TEXT,
                brand        TEXT,
                description  TEXT,
                product_kind TEXT NOT NULL DEFAULT 'variant',
                barcode      TEXT,
                created_at   TEXT,
                archived_at  TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_products_category ON products(category)")
        done("134a_products")
    add_col("134b_inventory_product_id", "inventory", "product_id",
            "ALTER TABLE inventory ADD COLUMN product_id INTEGER REFERENCES products(id)")
    add_col("134c_inventory_variant_label", "inventory", "variant_label",
            "ALTER TABLE inventory ADD COLUMN variant_label TEXT")
    if need("134c2_inventory_product_idx"):
        if "product_id" in cols("inventory"):
            c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_product ON inventory(product_id)")
        done("134c2_inventory_product_idx")
    if need("134d_attribute_defs"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS attribute_defs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_type      TEXT NOT NULL DEFAULT 'global',
                scope_value     TEXT,
                name            TEXT NOT NULL,
                input_type      TEXT NOT NULL DEFAULT 'enum',
                options         TEXT,
                is_variant_axis INTEGER NOT NULL DEFAULT 1,
                sort_order      INTEGER NOT NULL DEFAULT 0,
                created_at      TEXT,
                UNIQUE(scope_type, scope_value, name)
            )
        """)
        done("134d_attribute_defs")
    if need("134e_item_attributes"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS item_attributes (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                inventory_id INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
                name         TEXT NOT NULL,
                value        TEXT,
                UNIQUE(inventory_id, name)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_item_attributes_inv ON item_attributes(inventory_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_item_attributes_nv ON item_attributes(name, value)")
        done("134e_item_attributes")
    if need("134f_product_attributes"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS product_attributes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                name       TEXT NOT NULL,
                value      TEXT,
                UNIQUE(product_id, name)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_product_attributes_pid ON product_attributes(product_id)")
        done("134f_product_attributes")

    # ── 135: promotions (automatic POS discounts, time/quantity bound) ──────
    # A promo applies a % off to an item, a category, or the whole store while
    # it's live (date window + optional quantity cap). The cap is enforced
    # server-side at checkout via used_quantity, so "first N units" can't be
    # over-spent. pos_sale_items.promotion_id records which promo hit a line.
    if need("135a_promotions"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS promotions (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                name           TEXT NOT NULL,
                scope_type     TEXT NOT NULL DEFAULT 'all',
                scope_value    TEXT,
                discount_type  TEXT NOT NULL DEFAULT 'percent',
                discount_value REAL NOT NULL DEFAULT 0,
                start_date     TEXT,
                end_date       TEXT,
                max_quantity   INTEGER,
                used_quantity  INTEGER NOT NULL DEFAULT 0,
                active         INTEGER NOT NULL DEFAULT 1,
                created_at     TEXT,
                archived_at    TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_promotions_active ON promotions(active, scope_type)")
        done("135a_promotions")
    add_col("135b_pos_items_promo", "pos_sale_items", "promotion_id",
            "ALTER TABLE pos_sale_items ADD COLUMN promotion_id INTEGER REFERENCES promotions(id)")

    # ── 136: owner-defined category registry ────────────────────────────────
    # Categories were hardcoded per module; this lets the owner manage them in
    # Settings, per domain (inventory/expense/asset/project). Stored category
    # VALUES on records are unchanged — this table only feeds the pickers.
    if need("136a_categories"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                domain      TEXT NOT NULL,
                name        TEXT NOT NULL,
                sort_order  INTEGER NOT NULL DEFAULT 0,
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT,
                archived_at TEXT,
                UNIQUE(domain, name)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_categories_domain ON categories(domain, active)")
        done("136a_categories")

    # 136b — owner-defined GL account per expense category. NULL/blank means
    # "use the built-in default map, falling back to Other Expense" so existing
    # categories keep their current ledger behaviour until explicitly mapped.
    add_col("136b_categories_gl", "categories", "account_code",
            "ALTER TABLE categories ADD COLUMN account_code TEXT")

    # 137 — notification message i18n. Backend-generated notifications store a
    # stable msg_key + JSON params so the list endpoint can re-render title/body
    # in the viewer's language. The plain title/body columns stay populated in
    # English as the canonical fallback (legacy rows, dedup, any non-UI reader).
    add_col("137a_notif_msg_key", "notifications", "msg_key",
            "ALTER TABLE notifications ADD COLUMN msg_key TEXT")
    add_col("137b_notif_params", "notifications", "params",
            "ALTER TABLE notifications ADD COLUMN params TEXT")

    # 138 — tamper-evident audit-log hash chain (row_hash + prev_hash). Existing
    # rows stay NULL (legacy); verification chains from the first hashed row.
    add_col("138a_audit_prev_hash", "audit_log", "prev_hash",
            "ALTER TABLE audit_log ADD COLUMN prev_hash TEXT")
    add_col("138b_audit_row_hash", "audit_log", "row_hash",
            "ALTER TABLE audit_log ADD COLUMN row_hash TEXT")

    # ── 139: client communications (email / WhatsApp) ───────────────────────
    # document_shares issues a capability URL for one document so a client can
    # open it without an account. Only the SHA-256 of the token is stored: a
    # dump of this table yields no working links, the same reasoning as password
    # hashes. Tokens live in the TENANT schema and the link is served from the
    # tenant's own host, so a token from one customer simply does not exist for
    # another — isolation comes from the schema, not from a check we might
    # forget to write.
    if need("139a_document_shares"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS document_shares (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type  TEXT NOT NULL,          -- 'invoice' | 'quotation'
                entity_id    INTEGER NOT NULL,
                token_hash   TEXT NOT NULL UNIQUE,
                expires_at   TEXT,                   -- NULL = no expiry
                revoked_at   TEXT,
                view_count   INTEGER NOT NULL DEFAULT 0,
                last_seen_at TEXT,
                created_by   INTEGER,
                created_at   TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_doc_shares_entity "
                  "ON document_shares(entity_type, entity_id)")
        done("139a_document_shares")

    # The sent-log. Kept even when sending fails, because "did it go out?" is
    # the question this answers in a payment dispute, and a silent failure is
    # exactly what would make the answer wrong.
    #
    # WhatsApp in phase 1 is a wa.me deep link the user's own app sends, so
    # delivery is unknowable from here. Its status is recorded as 'opened'
    # rather than 'sent' — claiming delivery we cannot observe would make the
    # log lie.
    if need("139b_communications_log"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS communications_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                channel     TEXT NOT NULL,           -- 'email' | 'whatsapp'
                entity_type TEXT NOT NULL,
                entity_id   INTEGER NOT NULL,
                recipient   TEXT,
                subject     TEXT,
                status      TEXT NOT NULL,           -- 'sent'|'opened'|'failed'
                error       TEXT,
                share_id    INTEGER REFERENCES document_shares(id),
                sent_by     INTEGER,
                sent_at     TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_comms_entity "
                  "ON communications_log(entity_type, entity_id, sent_at)")
        done("139b_communications_log")

    # ── 140: link a document line to stock, and snapshot its promotion ──────
    # Invoice and quotation lines carried only a free-text `name`, so nothing
    # could tell which stock item a line referred to. Promotions are looked up
    # by inventory id, so without this a promotion could only ever be matched by
    # name — which silently misprices the moment an item is renamed.
    #
    # `promotion_id` records WHICH promotion produced the discount. Without it
    # the reduction is unexplainable in a dispute: the line just shows a smaller
    # number than the price list. It is a snapshot, like `tax_rate` — editing or
    # ending a promotion must never retroactively change a document that was
    # already issued.
    #
    # Both are nullable: a manually typed line has neither, and that is normal.
    if need("140a_line_inventory_link"):
        for tbl in ("invoice_items", "quotation_items"):
            for col, decl in (("inventory_id", "INTEGER"),
                              ("promotion_id", "INTEGER")):
                try:
                    c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {decl}")
                except Exception:
                    pass          # already present — the migration is idempotent
        c.execute("CREATE INDEX IF NOT EXISTS idx_invoice_items_inventory "
                  "ON invoice_items(inventory_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_quotation_items_inventory "
                  "ON quotation_items(inventory_id)")
        done("140a_line_inventory_link")

    # ── 141: per-line discount as a PERCENTAGE ──────────────────────────────
    # `discount` holds a money amount, which is what the pricing engine, the
    # ledger and every issued document depend on — so it stays the authoritative
    # figure and is NOT replaced. This adds the percentage the operator actually
    # typed, alongside it.
    #
    # Two reasons the percentage has to be stored rather than derived:
    #
    #   * Deriving it back from the amount loses precision and can print an
    #     absurd figure on a reissued document — 33.333333% where someone typed
    #     a third off.
    #   * Promotions ARE percentages. Storing only the money meant a document
    #     could not say "10% off" even though that is exactly what was agreed.
    #
    # Nullable on purpose: every line written before this migration has an
    # amount and no percentage, and those documents must keep their exact money.
    # A NULL means "amount was given directly" and the amount is used as-is.
    if need("141a_line_discount_pct"):
        for tbl in ("invoice_items", "quotation_items"):
            try:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN discount_pct REAL")
            except Exception:
                pass          # already present — the migration is idempotent
        done("141a_line_discount_pct")

    if need("142a_company_logo"):
        # The logo moves OFF the filesystem and into the database.
        #
        # It used to be a single file, `static/logo.png`, resolved relative to
        # the running process. That is wrong twice over on a hosted deployment:
        # `static/` is baked into the image at build time with no volume behind
        # it, so an uploaded logo is destroyed by the next deploy; and one path
        # serves every tenant, so whoever uploaded last replaced everyone
        # else's branding on their invoices.
        #
        # In the database it is per-tenant for free — each customer owns their
        # own schema — and it survives redeploys. Attachments already store
        # their bytes this way.
        c.execute("""
            CREATE TABLE IF NOT EXISTS company_logo (
                id         INTEGER PRIMARY KEY CHECK (id = 1),
                data       BLOB NOT NULL,
                mime       TEXT NOT NULL,
                filename   TEXT,
                size_bytes INTEGER,
                updated_at TEXT
            )
        """)
        done("142a_company_logo")

    # ── 143: receipt vouchers (سند قبض) ─────────────────────────────────────
    # The numbered receipt a customer is handed when they pay. The number is a
    # ROW, not a counter in settings, because a numbered financial document has
    # to be auditable — and because storing it is what makes reprinting return
    # the same number instead of minting a new one.
    #
    # UNIQUE(invoice_id) is the whole design in one constraint. A voucher shows
    # what has been paid on its invoice TO DATE, so it must be one document that
    # gets reprinted as instalments arrive. Were a second printing to mint a
    # second number, a customer paying 100 and then 150 would hold vouchers
    # reading 100 and 250 — receipts for 350 against 250 received. The
    # constraint makes that unrepresentable rather than merely discouraged.
    if need("143a_receipt_vouchers"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS receipt_vouchers (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id) ON DELETE CASCADE,
                number     TEXT NOT NULL,
                created_by INTEGER,
                created_at TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_receipt_vouchers_invoice "
                  "ON receipt_vouchers(invoice_id)")
        done("143a_receipt_vouchers")

    # ── 144: service module — customer equipment and the jobs done on it ─────
    # A machine is a real record rather than a text field on the job, so a
    # customer's equipment carries its own service history.
    if need("144a_service_equipment"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS service_equipment (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id     INTEGER NOT NULL REFERENCES clients(id),
                name          TEXT NOT NULL,
                manufacturer  TEXT,
                model         TEXT,
                -- Deliberately NOT unique: serials collide across manufacturers
                -- and arrive blank often enough that a constraint would block
                -- legitimate data entry.
                serial_number TEXT,
                install_date  TEXT,
                location      TEXT,
                inventory_id  INTEGER REFERENCES inventory(id),
                notes         TEXT,
                branch_id     INTEGER REFERENCES warehouses(id),
                created_at    TEXT NOT NULL,
                archived_at   TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_service_equipment_client "
                  "ON service_equipment(client_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_service_equipment_serial "
                  "ON service_equipment(serial_number)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_service_equipment_branch "
                  "ON service_equipment(branch_id)")
        done("144a_service_equipment")

    # There is deliberately no 'Invoiced' status: whether a job has been billed
    # is derived from invoices.service_job_id, so it cannot drift out of step
    # when an invoice is voided.
    if need("144b_service_jobs"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS service_jobs (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                job_number     TEXT NOT NULL UNIQUE,
                client_id      INTEGER NOT NULL REFERENCES clients(id),
                -- Nullable: a one-off callout need not be against a machine
                -- the customer has registered.
                equipment_id   INTEGER REFERENCES service_equipment(id),
                job_type       TEXT NOT NULL DEFAULT 'Repair',
                status         TEXT NOT NULL DEFAULT 'Draft',
                priority       TEXT NOT NULL DEFAULT 'Normal',
                scheduled_date TEXT,
                completed_at   TEXT,
                assigned_to    INTEGER REFERENCES users(id),
                reported_fault TEXT,
                work_done      TEXT,
                -- One warehouse per job: a technician does not draw one gasket
                -- from MAIN and another from BRANCH-B on the same visit.
                warehouse_id   INTEGER REFERENCES warehouses(id),
                branch_id      INTEGER REFERENCES warehouses(id),
                parts_cost     REAL NOT NULL DEFAULT 0,
                subtotal       REAL NOT NULL DEFAULT 0,
                tax_total      REAL NOT NULL DEFAULT 0,
                total          REAL NOT NULL DEFAULT 0,
                cancel_reason  TEXT,
                created_by     INTEGER,
                created_at     TEXT NOT NULL,
                updated_at     TEXT,
                archived_at    TEXT
            )
        """)
        for _col in ("status", "client_id", "equipment_id", "scheduled_date", "branch_id"):
            c.execute(f"CREATE INDEX IF NOT EXISTS idx_service_jobs_{_col} "
                      f"ON service_jobs({_col})")
        done("144b_service_jobs")

    # A line is either a stocked PART (consumes inventory, carries a cost) or a
    # flat CHARGE (labour, callout, fee). No hours: the product decision was
    # flat-fee labour, so there is nothing to multiply.
    if need("144c_service_job_lines"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS service_job_lines (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id       INTEGER NOT NULL REFERENCES service_jobs(id) ON DELETE CASCADE,
                line_type    TEXT NOT NULL DEFAULT 'charge',
                inventory_id INTEGER REFERENCES inventory(id),
                name         TEXT NOT NULL,
                quantity     REAL NOT NULL DEFAULT 1,
                unit_price   REAL NOT NULL DEFAULT 0,
                discount     REAL NOT NULL DEFAULT 0,
                discount_pct REAL,
                tax_rate_id  INTEGER REFERENCES tax_rates(id),
                tax_rate     REAL,
                tax_amount   REAL,
                -- Cost snapshot, written when the part is actually consumed.
                -- consumed_at non-NULL is the marker that stock and the ledger
                -- have both been touched for this line.
                unit_cost    REAL,
                cost_total   REAL,
                consumed_at  TEXT,
                line_no      INTEGER NOT NULL DEFAULT 0
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_service_job_lines_job "
                  "ON service_job_lines(job_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_service_job_lines_item "
                  "ON service_job_lines(inventory_id)")
        done("144c_service_job_lines")

    # The partial unique index is what makes "a job is invoiced at most once" a
    # constraint rather than a code path — the same move as
    # receipt_vouchers.UNIQUE(invoice_id).
    add_col("144d_invoice_service_link", "invoices", "service_job_id",
            "ALTER TABLE invoices ADD COLUMN service_job_id INTEGER "
            "REFERENCES service_jobs(id)")
    if need("144d_invoice_service_link_idx"):
        if "invoices" in all_tables() and "service_job_id" in cols("invoices"):
            # One LIVE invoice per job. `voided_at IS NULL` is load-bearing:
            # without it a voided invoice permanently blocks re-billing the job,
            # and the module's rule is that voiding frees the work to be
            # invoiced again.
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_service_job "
                      "ON invoices(service_job_id) "
                      "WHERE service_job_id IS NOT NULL AND voided_at IS NULL")
        done("144d_invoice_service_link_idx")

    # 144d shipped this index without the voided_at predicate, which made a
    # voided invoice block its job from ever being billed again. Recreated
    # rather than amended in place, so a database that already ran 144d is
    # corrected too.
    if need("144g_invoice_service_link_idx_live_only"):
        if "invoices" in all_tables() and "service_job_id" in cols("invoices"):
            c.execute("DROP INDEX IF EXISTS idx_invoices_service_job")
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_service_job "
                      "ON invoices(service_job_id) "
                      "WHERE service_job_id IS NOT NULL AND voided_at IS NULL")
        done("144g_invoice_service_link_idx_live_only")

    # Which revenue account a line credits when the invoice is PAID. NULL means
    # 4000 Sales Revenue, so every existing row keeps its current behaviour.
    add_col("144e_invoice_item_revenue_account", "invoice_items", "revenue_account",
            "ALTER TABLE invoice_items ADD COLUMN revenue_account TEXT")

    # Separating service revenue from goods revenue is the whole reason the
    # owner asked for the split; without this account the income statement
    # cannot answer "what did maintenance earn us".
    if need("144f_account_4100"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES (?,?,?,?,?,1,1,?)",
            ("4100", "Service Revenue", "Income", "Operating Income", "credit", _ts),
        )
        done("144f_account_4100")

    # Raising an invoice now books a receivable, and cash-basis recognition means
    # its credit side is a liability until the money arrives. Without this
    # account that posting has nowhere to land and every invoice would 500.
    if need("146_account_2400"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES (?,?,?,?,?,1,1,?)",
            ("2400", "Deferred Revenue", "Liability", "Current Liability", "credit", _ts),
        )
        done("146_account_2400")

    # ── 151: account roles ────────────────────────────────────────────────
    # Which account plays which PART, rather than which number it happens to
    # have. The postings say "the receivable account"; this table says what
    # that is for this tenant.
    #
    # It exists because the chart of accounts is not universal. Lebanon's
    # statutory plan puts customers in class 4 and cash in class 5, where this
    # chart uses 1100 and 1000 — and the digits do not merely differ, they mean
    # different things: 1 is equity there and assets here. Hardcoding "1100"
    # across the backend made one chart the only chart.
    #
    # Seeded with exactly the codes the constants in accounting.py already use,
    # so nothing about existing behaviour changes on upgrade. A tenant on a
    # different chart re-points the roles; the posting code never learns which
    # chart it is on.
    if need("151_account_roles"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS account_roles (
                role       TEXT PRIMARY KEY,
                code       TEXT NOT NULL,
                updated_at TEXT
            )
        """)
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        for _role, _code in _DEFAULT_ACCOUNT_ROLES:
            c.execute(
                "INSERT OR IGNORE INTO account_roles (role, code, updated_at) "
                "VALUES (?,?,?)", (_role, _code, _ts))
        done("151_account_roles")

    # An account name in Arabic, and whether it may be posted to. Lebanon's
    # statutory chart is published in Arabic and is a TREE: 41 is the customer
    # heading, 4111 is the account a sale actually lands in. Posting to a
    # heading would double-count it against its own children.
    #
    # Both default to today's behaviour — no Arabic name, everything postable —
    # so the existing flat chart is unaffected.
    add_col("152a_coa_name_ar", "chart_of_accounts", "name_ar",
            "ALTER TABLE chart_of_accounts ADD COLUMN name_ar TEXT")
    add_col("152b_coa_postable", "chart_of_accounts", "is_postable",
            "ALTER TABLE chart_of_accounts ADD COLUMN is_postable INTEGER NOT NULL DEFAULT 1")

    # ── 153: rates get a currency and a date they take effect ─────────────
    # The table held one rate — LBP per USD, latest wins. Two things were
    # missing: which currency a rate is for, and the date from which it
    # applies. A transaction dated last month should convert at last month's
    # rate, not at whatever was typed in this morning.
    #
    # Both columns are additive and defaulted so existing rows keep their
    # meaning: every rate already recorded is an LBP rate, effective the day it
    # was entered. Nothing already converted is restated — amounts are stored
    # in USD, so history is fixed at the moment it was written and this only
    # changes which rate a NEW conversion picks up.
    add_col("153a_rate_currency", "exchange_rates", "currency",
            "ALTER TABLE exchange_rates ADD COLUMN currency TEXT NOT NULL DEFAULT 'LBP'")
    add_col("153b_rate_effective", "exchange_rates", "effective_date",
            "ALTER TABLE exchange_rates ADD COLUMN effective_date TEXT")
    if need("153c_rate_effective_backfill"):
        if "exchange_rates" in all_tables():
            c.execute(
                "UPDATE exchange_rates SET effective_date = substr(created_at, 1, 10) "
                "WHERE effective_date IS NULL AND created_at IS NOT NULL")
            c.execute("CREATE INDEX IF NOT EXISTS idx_exchange_rates_lookup "
                      "ON exchange_rates(currency, effective_date)")
        done("153c_rate_effective_backfill")

    # ── 154: bank accounts ────────────────────────────────────────────────
    # Where money actually sits. Cash drawers already answer this for notes in
    # a till; a bank transfer had nowhere to say WHICH account it landed in,
    # so every bank movement piled into one ledger line and no balance could be
    # reconciled against a statement.
    #
    # Each account carries its own chart code, so postings land per account
    # rather than in a shared "Cash & Bank". On Lebanon's chart these are
    # sub-accounts of 512 بنوك, which is how that plan expects a business to
    # keep more than one.
    if need("154a_bank_accounts"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS bank_accounts (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                name           TEXT    NOT NULL,
                bank_name      TEXT,
                account_number TEXT,
                iban           TEXT,
                swift          TEXT,
                currency       TEXT    NOT NULL DEFAULT 'USD',
                account_code   TEXT,
                opening_balance REAL   NOT NULL DEFAULT 0,
                is_active      INTEGER NOT NULL DEFAULT 1,
                notes          TEXT,
                branch_id      INTEGER,
                archived_at    TEXT,
                created_at     TEXT    NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_bank_accounts_active "
                  "ON bank_accounts(is_active)")
        done("154a_bank_accounts")

    # Which bank account a movement went through. Nullable throughout: every
    # payment and expense already recorded predates the question, and a cash
    # sale never has an answer.
    add_col("154b_payment_bank", "invoice_payments", "bank_account_id",
            "ALTER TABLE invoice_payments ADD COLUMN bank_account_id INTEGER")
    add_col("154c_expense_bank", "expenses", "bank_account_id",
            "ALTER TABLE expenses ADD COLUMN bank_account_id INTEGER")

    # The bank role. This chart merges cash and bank into 1000 "Cash & Bank",
    # so that is where it points until a tenant separates them; Lebanon's plan
    # keeps 53 الصندوق apart from 512 بنوك and points it at the latter.
    if need("154d_bank_role"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT OR IGNORE INTO account_roles (role, code, updated_at) "
                  "VALUES ('bank', '1000', ?)", (_ts,))
        done("154d_bank_role")

    # ── 155: what the books need to know about a customer ─────────────────
    # Four things an invoice cannot be raised properly without, all of which
    # were being carried in someone's head or in the notes field.
    #
    # Every column defaults to today's behaviour: no financial id, the company's
    # own currency, VAT charged as normal, instalments not offered. An existing
    # customer is unchanged in every respect until somebody edits them.
    add_col("155a_client_financial_id", "clients", "financial_id",
            "ALTER TABLE clients ADD COLUMN financial_id TEXT")
    # NULL means "whatever the company bills in" rather than a hardcoded USD,
    # so changing the company currency does not orphan every customer.
    add_col("155b_client_currency", "clients", "preferred_currency",
            "ALTER TABLE clients ADD COLUMN preferred_currency TEXT")
    # 'subject' is the default because it is the status of nearly every customer
    # and the one the system has always assumed. An exempt customer is the
    # exception being made expressible.
    add_col("155c_client_vat_status", "clients", "vat_status",
            "ALTER TABLE clients ADD COLUMN vat_status TEXT NOT NULL DEFAULT 'subject'")
    # A default the invoice may override, not a rule it must obey.
    add_col("155d_client_installments", "clients", "allow_installments",
            "ALTER TABLE clients ADD COLUMN allow_installments INTEGER NOT NULL DEFAULT 0")
    add_col("155e_client_inst_count", "clients", "default_installment_count",
            "ALTER TABLE clients ADD COLUMN default_installment_count INTEGER")
    add_col("155f_client_inst_freq", "clients", "default_installment_frequency",
            "ALTER TABLE clients ADD COLUMN default_installment_frequency TEXT")

    # ── 156: an invoice remembers where it came from ──────────────────────
    # Sales, POS, service and projects all raise invoices into one table and
    # one id sequence — the number has always been derived from the row id, so
    # they never actually collided. What differed was the PREFIX, which made
    # the origin part of the document's identity: renumber a POS sale and you
    # have changed what the customer's receipt says.
    #
    # Origin moves into its own two columns instead, so one number series can
    # run across every source while a POS sale is still identifiable as one.
    add_col("156a_invoice_source_type", "invoices", "source_type",
            "ALTER TABLE invoices ADD COLUMN source_type TEXT")
    add_col("156b_invoice_source_ref", "invoices", "source_reference",
            "ALTER TABLE invoices ADD COLUMN source_reference TEXT")

    # ── 157: recurring costs recognise in full unless told otherwise ───────
    # A quarterly bill was always split across the three months it covered,
    # with the unexpired part held in prepaid. That is right for something
    # genuinely paid in advance — insurance, a year of rent — and wrong for a
    # cost that simply recurs, where the expense belongs in the month it was
    # incurred.
    #
    # It becomes a choice per template, defaulting to OFF: full recognition on
    # the payment date. Occurrences already generated keep their prepaid
    # entries; this changes what happens next, not what happened.
    add_col("157_recurring_spread", "recurring_expenses", "spread_across_period",
            "ALTER TABLE recurring_expenses ADD COLUMN spread_across_period "
            "INTEGER NOT NULL DEFAULT 0")

    # Backfill from what the rows already say. Nothing is renumbered: every
    # invoice keeps the number it was issued under, printed and possibly filed
    # with an accountant. This only records what each one already was.
    if need("156c_invoice_source_backfill"):
        if "invoices" in all_tables():
            if "pos_sales" in all_tables():
                c.execute(
                    "UPDATE invoices SET source_type='pos' "
                    " WHERE source_type IS NULL AND id IN "
                    "   (SELECT invoice_id FROM pos_sales)")
            if "service_jobs" in all_tables():
                c.execute(
                    "UPDATE invoices SET source_type='service', "
                    "  source_reference = (SELECT j.job_number FROM service_jobs j "
                    "                       WHERE j.id = invoices.service_job_id) "
                    " WHERE source_type IS NULL AND service_job_id IS NOT NULL")
            if "quotations" in all_tables():
                c.execute(
                    "UPDATE invoices SET source_type='quotation', "
                    "  source_reference = (SELECT q.quote_number FROM quotations q "
                    "                       WHERE q.id = invoices.quotation_id) "
                    " WHERE source_type IS NULL AND quotation_id IS NOT NULL")
            c.execute(
                "UPDATE invoices SET source_type='project' "
                " WHERE source_type IS NULL AND project_id IS NOT NULL")
            # Everything left was raised directly on the Invoices screen.
            c.execute("UPDATE invoices SET source_type='sales' WHERE source_type IS NULL")
            c.execute("CREATE INDEX IF NOT EXISTS idx_invoices_source "
                      "ON invoices(source_type)")
        done("156c_invoice_source_backfill")

    # Grant the new `costs` capability on upgrade. Without this every existing
    # install silently loses cost everywhere the moment the stripping lands —
    # including for the owner, who would have no way to grant it back except by
    # editing each role by hand.
    if need("150_costs_capability"):
        for _role in ('Business Owner', 'Branch Manager', 'Manager',
                      'Finance Manager', 'Accountant', 'Auditor',
                      'Procurement Officer', 'Inventory',
                      'Production Manager', 'Operations Manager'):
            row = c.execute("SELECT id FROM roles WHERE name=?", (_role,)).fetchone()
            if not row:
                continue
            c.execute(
                "INSERT INTO role_permissions "
                "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
                "VALUES (?,?,1,0,0,0,0) "
                "ON CONFLICT(role_id, module) DO NOTHING",
                (row[0], 'costs'))
        done("150_costs_capability")

    # Hourly staff. `salary` has always meant a MONTHLY figure, so an employee
    # paid by the hour had nowhere to record their rate and payroll had nothing
    # to work from — the month's pay had to be multiplied out by hand and typed
    # over the prefilled figure, every month, with nothing recording how it was
    # reached.
    add_col("149a_employee_pay_type", "hr_employees", "pay_type",
            "ALTER TABLE hr_employees ADD COLUMN pay_type TEXT DEFAULT 'Salaried'")
    add_col("149b_employee_hourly_rate", "hr_employees", "hourly_rate",
            "ALTER TABLE hr_employees ADD COLUMN hourly_rate REAL DEFAULT 0")
    # Stored ON the line, not recomputed at read time: a payslip has to keep
    # saying what it said the day it was paid, even after the employee's rate
    # changes or an attendance day is corrected.
    add_col("149c_payroll_line_hours", "hr_payroll_lines", "hours_worked",
            "ALTER TABLE hr_payroll_lines ADD COLUMN hours_worked REAL DEFAULT 0")
    add_col("149d_payroll_line_rate", "hr_payroll_lines", "hourly_rate",
            "ALTER TABLE hr_payroll_lines ADD COLUMN hourly_rate REAL DEFAULT 0")

    # Which expense rows came from ONE recurring payment. A quarterly bill now
    # produces three monthly rows, and they are a single real event: voiding one
    # has to undo the payment behind all three, or the prepayment it created is
    # stranded on the balance sheet with nothing left to release it.
    add_col("148_expense_occurrence", "expenses", "recurring_occurrence_id",
            "ALTER TABLE expenses ADD COLUMN recurring_occurrence_id INTEGER")

    # Recurring costs that cover several months are held here and released one
    # month at a time, so the account has to exist before the first quarterly
    # template runs or the posting has nowhere to land.
    if need("147_account_1300"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES (?,?,?,?,?,1,1,?)",
            ("1300", "Prepaid Expenses", "Asset", "Current Asset", "debit", _ts),
        )
        done("147_account_1300")

    # ── 145: instalment plans — an agreed schedule against ONE invoice ───────
    # A plan is a schedule, not a set of invoices. Revenue and VAT are already
    # recognised on payment and already proportional, so an instalment needs no
    # accounting of its own; what it needs is a due date the arrears reporting
    # can see, which a single invoice-level due_date cannot express.
    #
    # There is deliberately NO status column and no allocation table. Which
    # instalments are settled is derived by comparing cumulative paid against
    # cumulative scheduled, so the only number of record stays the invoice's own
    # total_paid and the two cannot drift apart.
    if need("145a_invoice_installments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS invoice_installments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
                seq         INTEGER NOT NULL,
                due_date    TEXT NOT NULL,
                amount      REAL NOT NULL,
                note        TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_installments_invoice_seq "
                  "ON invoice_installments(invoice_id, seq)")
        # The arrears sweep walks unpaid instalments by date across every
        # invoice, so that is the index it needs.
        c.execute("CREATE INDEX IF NOT EXISTS idx_installments_due "
                  "ON invoice_installments(due_date)")
        done("145a_invoice_installments")

    # ── 158: a reservation that knows who it is for ───────────────────────
    # `inventory.reserved_quantity` has existed since manufacturing needed it,
    # and it is a bare number. It cannot say whose reservation it is, so it
    # cannot be released safely — subtracting three units might take them off
    # somebody else's hold — and it cannot be shown to anyone.
    #
    # The counter STAYS as the aggregate every availability check already
    # reads, so nothing that consults it needs to change and manufacturing's
    # arithmetic is untouched. This table records the customer holds behind it.
    if need("158_stock_reservations"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS stock_reservations (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                inventory_id  INTEGER NOT NULL REFERENCES inventory(id),
                client_id     INTEGER REFERENCES clients(id),
                quantity      REAL    NOT NULL,
                status        TEXT    NOT NULL DEFAULT 'held',
                note          TEXT,
                warehouse_id  INTEGER REFERENCES warehouses(id),
                created_at    TEXT    NOT NULL,
                created_by    INTEGER REFERENCES users(id),
                closed_at     TEXT,
                closed_by     INTEGER REFERENCES users(id)
            )
        """)
        # Availability is recomputed per item constantly; held rows are the
        # only ones that count against it.
        c.execute("CREATE INDEX IF NOT EXISTS idx_reservations_item "
                  "ON stock_reservations(inventory_id, status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_reservations_client "
                  "ON stock_reservations(client_id, status)")
        done("158_stock_reservations")

    # ── 159: one payment, however many invoices it settled ────────────────
    # A customer hands over money for "the account" and it is split into one
    # invoice_payments row per invoice — which is what keeps every balance and
    # statement working, and what leaves the payment itself with no identity.
    # Only the first row carries the idempotency key (the column is unique), so
    # nothing tied the rows together and no document could be written for the
    # thing the customer actually did.
    #
    # This is that thing: the receipt they are handed names every invoice their
    # money reached. The allocation rows are unchanged apart from a pointer
    # back to it, so nothing downstream has to learn about batches.
    if need("159_customer_payments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS customer_payments (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id      INTEGER NOT NULL REFERENCES clients(id),
                amount         REAL    NOT NULL,
                currency       TEXT    NOT NULL DEFAULT 'USD',
                paid_amount    REAL,
                exchange_rate  REAL,
                method         TEXT,
                note           TEXT,
                voucher_number TEXT,
                created_at     TEXT    NOT NULL,
                created_by     INTEGER REFERENCES users(id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_customer_payments_client "
                  "ON customer_payments(client_id)")
        # One voucher number per payment, enforced by the database: a reprint
        # must hand back the same number, never mint a second receipt for money
        # received once.
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_customer_payments_voucher "
                  "ON customer_payments(voucher_number) "
                  "WHERE voucher_number IS NOT NULL")
        done("159_customer_payments")

    # ── 160: euro cash gets its own account ───────────────────────────────
    # EUR was accepted as tender but had nowhere to land, so euro notes posted
    # into the dollar cash account — mixing a non-functional currency into the
    # functional one, which is the exact IAS 21 problem the LBP account exists
    # to avoid. Nothing already posted is moved: this is where euro goes from
    # here, and a balance sitting in 1000 from before stays where the books
    # say it went.
    if need("160_cash_eur"):
        _ts160 = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('1020','Cash — EUR','Asset','Current Asset','debit',1,1,?)",
            (_ts160,))
        c.execute("INSERT OR IGNORE INTO account_roles (role, code, updated_at) "
                  "VALUES ('cash_eur','1020',?)", (_ts160,))
        done("160_cash_eur")

    add_col("159a_payment_batch", "invoice_payments", "customer_payment_id",
            "ALTER TABLE invoice_payments ADD COLUMN customer_payment_id INTEGER "
            "REFERENCES customer_payments(id)")

    # ── 161: a sales document remembers the currency it was agreed in ─────
    # The money columns on these tables are the BASE (functional) currency and
    # they stay that way. Forty-odd readers — the ledger, every report, every
    # balance — go on reading them and go on being right.
    #
    # What is added beside them is the currency the customer actually agreed,
    # the amounts in that currency, and the rate used to translate them at the
    # moment the document was recognised. That rate is stored, never
    # re-derived, so a rate entered next month cannot restate a document
    # issued today.
    #
    # A NULL txn_ column means the document is denominated in the base currency
    # and the base figure IS the original — which is true of every row already
    # on the books. Nothing historical is written to at all.
    for _tbl, _cols in (
        ("invoices", ("txn_amount", "txn_subtotal", "txn_tax_total")),
        ("quotations", ("txn_total", "txn_tax_total")),
        ("service_jobs", ("txn_total", "txn_subtotal", "txn_tax_total")),
    ):
        add_col(f"161_{_tbl}_currency", _tbl, "currency",
                f"ALTER TABLE {_tbl} ADD COLUMN currency TEXT")
        add_col(f"161_{_tbl}_rate", _tbl, "exchange_rate",
                f"ALTER TABLE {_tbl} ADD COLUMN exchange_rate REAL")
        for _c in _cols:
            add_col(f"161_{_tbl}_{_c}", _tbl, _c,
                    f"ALTER TABLE {_tbl} ADD COLUMN {_c} REAL")

    # Line prices too: dividing a base price back by the rate does not
    # reliably reproduce the figure the customer was quoted, and the lines
    # would stop summing to the total they are printed under.
    add_col("161_invoice_items_txn", "invoice_items", "txn_unit_price",
            "ALTER TABLE invoice_items ADD COLUMN txn_unit_price REAL")
    add_col("161_invoice_items_txn_tax", "invoice_items", "txn_tax_amount",
            "ALTER TABLE invoice_items ADD COLUMN txn_tax_amount REAL")
    add_col("161_quotation_items_txn", "quotation_items", "txn_unit_price",
            "ALTER TABLE quotation_items ADD COLUMN txn_unit_price REAL")
    add_col("161_quotation_items_txn_tax", "quotation_items", "txn_tax_amount",
            "ALTER TABLE quotation_items ADD COLUMN txn_tax_amount REAL")

    # ── 162: how much of the invoice's own currency a payment settled ─────
    # `amount` is the base value of the OBLIGATION settled — the debt measured
    # at the rate the invoice was recognised at. It has to stay that, because
    # "remaining" is `amount - SUM(payments.amount)` in forty places and a
    # foreign invoice paid in full has to reach zero.
    #
    # What the customer actually handed over is already recorded, in
    # paid_currency and paid_amount. The difference between the two is the
    # realised exchange gain or loss, and it is posted, not swept up.
    #
    # For an invoice in the company's own currency the two are the same
    # number, which is why nothing already on the books changes.
    add_col("162_payment_txn_amount", "invoice_payments", "txn_amount",
            "ALTER TABLE invoice_payments ADD COLUMN txn_amount REAL")
    add_col("162_payment_fx", "invoice_payments", "fx_difference",
            "ALTER TABLE invoice_payments ADD COLUMN fx_difference REAL")

    # ── 164: a payment plan against the ACCOUNT ──────────────────────────
    # A customer owing 4,000 who agrees to eight payments of 500 has agreed
    # one thing, not eight schedules pinned to whichever invoices happen to be
    # open today. Decomposing it onto the invoices at the moment it is agreed
    # looks equivalent and is not: a new invoice raised next week is outside
    # it, voiding one tears a hole in it, and nobody can be shown the eight
    # payments they actually agreed to.
    #
    # So the plan lives on the customer. Each payment against it is an
    # ordinary account payment and is allocated oldest-first exactly as any
    # other, which is what keeps every invoice, statement and ledger posting
    # working without learning about plans at all.
    if need("164_client_payment_plans"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS client_payment_plans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id   INTEGER NOT NULL REFERENCES clients(id),
                total       REAL    NOT NULL,
                frequency   TEXT    NOT NULL DEFAULT 'monthly',
                status      TEXT    NOT NULL DEFAULT 'active',
                note        TEXT,
                created_at  TEXT    NOT NULL,
                created_by  INTEGER REFERENCES users(id),
                closed_at   TEXT,
                closed_by   INTEGER REFERENCES users(id)
            )
        """)
        # One live plan per customer: two active agreements about the same
        # balance is not something anybody agreed to.
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_client_plan_active "
                  "ON client_payment_plans(client_id) WHERE status = 'active'")
        c.execute("""
            CREATE TABLE IF NOT EXISTS client_plan_installments (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id   INTEGER NOT NULL REFERENCES client_payment_plans(id)
                          ON DELETE CASCADE,
                seq       INTEGER NOT NULL,
                due_date  TEXT    NOT NULL,
                amount    REAL    NOT NULL
            )
        """)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_client_plan_seq "
                  "ON client_plan_installments(plan_id, seq)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_client_plan_due "
                  "ON client_plan_installments(due_date)")
        done("164_client_payment_plans")

    # Which plan a payment was made against. Nothing is stored about WHICH
    # instalment it settled: that is derived by comparing cumulative paid
    # against cumulative scheduled, exactly as the invoice plans do, so the
    # two can never drift apart.
    add_col("164a_payment_plan_link", "customer_payments", "plan_id",
            "ALTER TABLE customer_payments ADD COLUMN plan_id INTEGER "
            "REFERENCES client_payment_plans(id)")

    # ── 165: which bank a transfer went through ──────────────────────────
    # `bank_accounts` has existed since 154, with its own code in the chart so
    # a balance could be reconciled against a statement. Two tables could name
    # an account; the three below could not, so a card at the till, a
    # recurring standing order and a customer's account payment all had to be
    # taken on trust as cash.
    add_col("165_pos_bank", "pos_sales", "bank_account_id",
            "ALTER TABLE pos_sales ADD COLUMN bank_account_id INTEGER")
    add_col("165a_recurring_bank", "recurring_expenses", "bank_account_id",
            "ALTER TABLE recurring_expenses ADD COLUMN bank_account_id INTEGER")
    add_col("165b_customer_payment_bank", "customer_payments", "bank_account_id",
            "ALTER TABLE customer_payments ADD COLUMN bank_account_id INTEGER")

    # ── 166: paying a supplier and paying the staff ──────────────────────
    # Both move real money and neither recorded HOW. With no method there was
    # nothing to switch on, so both credited cash: a supplier settled by
    # transfer and a payroll paid into staff bank accounts both came out of
    # the till, which on a chart that separates the two is simply false.
    add_col("166_purchase_method", "purchases", "payment_method",
            "ALTER TABLE purchases ADD COLUMN payment_method TEXT")
    add_col("166a_purchase_bank", "purchases", "bank_account_id",
            "ALTER TABLE purchases ADD COLUMN bank_account_id INTEGER")
    add_col("166b_payroll_method", "hr_payroll_runs", "payment_method",
            "ALTER TABLE hr_payroll_runs ADD COLUMN payment_method TEXT")
    add_col("166c_payroll_bank", "hr_payroll_runs", "bank_account_id",
            "ALTER TABLE hr_payroll_runs ADD COLUMN bank_account_id INTEGER")

    # ── 167: an asset's cost, and what happens when it is sold ───────────
    # Depreciation was the only part of Fixed Assets that reached the ledger.
    # Buying posted nothing, so the cost never landed on the balance sheet and
    # accumulated depreciation piled into a contra-asset standing against
    # nothing. Selling posted nothing either: the gain or loss was computed,
    # shown to the operator and thrown away.
    #
    # Three roles were missing entirely. `1500 Fixed Assets` has been seeded
    # since the beginning and nothing has ever pointed at it.
    if need("167_asset_disposal_accounts"):
        _ts167 = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        for _code, _name, _type, _sub, _bal in (
            ("4920", "Gain on Asset Disposal", "Income",  "Other Income",  "credit"),
            ("6930", "Loss on Asset Disposal", "Expense", "Other Expense", "debit"),
        ):
            c.execute(
                "INSERT OR IGNORE INTO chart_of_accounts "
                "(code, name, type, subtype, normal_balance, is_system, "
                " is_active, created_at) VALUES (?,?,?,?,?,1,1,?)",
                (_code, _name, _type, _sub, _bal, _ts167))
        for _role, _code in (("fixed_asset", "1500"),
                             ("gain_on_disposal", "4920"),
                             ("loss_on_disposal", "6930")):
            c.execute("INSERT OR IGNORE INTO account_roles (role, code, updated_at) "
                      "VALUES (?,?,?)", (_role, _code, _ts167))
        done("167_asset_disposal_accounts")

    # How the asset was paid for, and whether it was bought through this system
    # at all. An asset the business already owned when the ERP arrived posts
    # nothing on registration — booking a purchase that happened three years
    # ago would invent a cash movement that never occurred.
    add_col("167a_asset_opening", "fixed_assets", "is_opening_balance",
            "ALTER TABLE fixed_assets ADD COLUMN is_opening_balance "
            "INTEGER NOT NULL DEFAULT 0")
    add_col("167b_asset_method", "fixed_assets", "payment_method",
            "ALTER TABLE fixed_assets ADD COLUMN payment_method TEXT")
    add_col("167c_asset_bank", "fixed_assets", "bank_account_id",
            "ALTER TABLE fixed_assets ADD COLUMN bank_account_id INTEGER")
    add_col("167d_asset_entry", "fixed_assets", "acquisition_entry_id",
            "ALTER TABLE fixed_assets ADD COLUMN acquisition_entry_id INTEGER")
    # The gain or loss was computed on disposal and discarded. Kept now, with
    # the entry that carried it, so the figure on the screen and the figure in
    # the books are the same one.
    add_col("167e_disposal_method", "fixed_assets", "disposal_method",
            "ALTER TABLE fixed_assets ADD COLUMN disposal_method TEXT")
    add_col("167f_disposal_bank", "fixed_assets", "disposal_bank_account_id",
            "ALTER TABLE fixed_assets ADD COLUMN disposal_bank_account_id INTEGER")
    add_col("167g_disposal_vat", "fixed_assets", "disposal_vat",
            "ALTER TABLE fixed_assets ADD COLUMN disposal_vat REAL")
    add_col("167h_disposal_gain", "fixed_assets", "disposal_gain_loss",
            "ALTER TABLE fixed_assets ADD COLUMN disposal_gain_loss REAL")
    add_col("167i_disposal_entry", "fixed_assets", "disposal_entry_id",
            "ALTER TABLE fixed_assets ADD COLUMN disposal_entry_id INTEGER")

    # Every asset already on the register was registered before any of this
    # existed, so none of them posted an acquisition. Marking them as opening
    # balances states that plainly rather than leaving them looking like
    # purchases whose entry went missing. What is still owed to the balance
    # sheet is handled deliberately, by the reconciliation in asset_opening.py.
    if need("167j_existing_assets_are_openings"):
        try:
            c.execute("UPDATE fixed_assets SET is_opening_balance = 1 "
                      " WHERE acquisition_entry_id IS NULL")
        except sqlite3.OperationalError:
            pass
        done("167j_existing_assets_are_openings")

    # ── 170: goods sold and paid for that are not on the shelf yet ─────
    # A customer wants five, there are two, the manager says the rest can be
    # got, and the customer pays for five. The two that exist leave stock at
    # the till; the three that do not are a promise, and a promise is not
    # inventory. Writing them as negative stock would make the count a
    # guess, and reserving them would drive availability below zero, which is
    # the same untruth from the other side.
    #
    # So they live here instead: what is owed, to whom, at what price, and how
    # much of it has since been allocated or handed over. `inventory.quantity`
    # is untouched by any of it.
    if need("170_sale_commitments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS sale_commitments (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id         INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
                invoice_item_id    INTEGER REFERENCES invoice_items(id) ON DELETE SET NULL,
                inventory_id       INTEGER NOT NULL REFERENCES inventory(id),
                client_id          INTEGER NOT NULL REFERENCES clients(id),
                quantity_ordered   REAL    NOT NULL,
                quantity_allocated REAL    NOT NULL DEFAULT 0,
                quantity_fulfilled REAL    NOT NULL DEFAULT 0,
                -- Frozen at the till. What the customer paid is what they paid,
                -- whatever the price does between now and the goods arriving.
                unit_price         REAL    NOT NULL DEFAULT 0,
                unit_tax           REAL    NOT NULL DEFAULT 0,
                status             TEXT    NOT NULL DEFAULT 'awaiting',
                warehouse_id       INTEGER REFERENCES warehouses(id),
                promised_date      TEXT,
                approved_by        INTEGER REFERENCES users(id),
                created_at         TEXT    NOT NULL,
                created_by         INTEGER REFERENCES users(id),
                closed_at          TEXT,
                closed_by          INTEGER REFERENCES users(id)
            )
        """)
        # Allocation walks the open rows for one item, oldest first.
        c.execute("CREATE INDEX IF NOT EXISTS idx_commitments_item "
                  "ON sale_commitments(inventory_id, status)")
        # "What is this customer still waiting for?" is asked from their record.
        c.execute("CREATE INDEX IF NOT EXISTS idx_commitments_client "
                  "ON sale_commitments(client_id, status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_commitments_invoice "
                  "ON sale_commitments(invoice_id)")
        # Each hand-over is its own event: two of three can arrive on Tuesday
        # and the last on Friday, and each posts its own entry. Keyed on this
        # row rather than the commitment so the second delivery is not mistaken
        # for a re-run of the first and silently dropped.
        c.execute("""
            CREATE TABLE IF NOT EXISTS commitment_deliveries (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                commitment_id INTEGER NOT NULL REFERENCES sale_commitments(id) ON DELETE CASCADE,
                quantity      REAL    NOT NULL,
                unit_cost     REAL    NOT NULL DEFAULT 0,
                warehouse_id  INTEGER REFERENCES warehouses(id),
                note          TEXT,
                created_at    TEXT    NOT NULL,
                created_by    INTEGER REFERENCES users(id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_commitment "
                  "ON commitment_deliveries(commitment_id)")
        done("170_sale_commitments")

    # ── 169: give back the names of users who were deleted ───────────
    # Deleting a user is a soft delete, but `username` is UNIQUE, so every
    # account ever deleted is still sitting on its name and cannot be recreated.
    # The delete path suffixes new ones; this reaches the rows that predate it.
    #
    # Idempotent by construction: the WHERE clause excludes a row whose name
    # already carries its own suffix, so running it again matches nothing.
    if need("169_free_deleted_usernames"):
        try:
            c.execute("UPDATE users SET username = username || '#deleted' || id "
                      " WHERE deleted_at IS NOT NULL "
                      "   AND username NOT LIKE ('%#deleted' || id)")
        except sqlite3.OperationalError:
            pass
        done("169_free_deleted_usernames")

    # ── 168: a service job is open or it is done ───────────────────
    # Draft, Scheduled and In Progress were three names for "not done yet".
    # Nothing in the module behaved differently across them: the same edits were
    # allowed, the same sheet printed, the same completion available. They were
    # three clicks that changed a word, on a workflow that has two steps — take
    # the call and print the sheet, then type up what came back and close it.
    #
    # Both statements are idempotent, which is what lets the Postgres side of
    # this run on every start: after the first pass, no row matches either.
    if need("168_service_two_states"):
        try:
            c.execute("UPDATE service_jobs SET status='Open' "
                      " WHERE status IN ('Draft','Scheduled','In Progress')")
            c.execute("UPDATE service_jobs SET status='Done' "
                      " WHERE status='Completed'")
        except sqlite3.OperationalError:
            pass
        done("168_service_two_states")

    # ── 163: currency differences an accountant can actually work with ────
    # A realised difference already records itself on the payment that caused
    # it. An unrealised one did not: the revaluation posted an entry with no
    # source id at all, so the only trace of WHY the books moved was a memo
    # string. That cannot be reconciled, reversed by reference, or explained
    # at year end.
    #
    # A run now records what was counted, what the books said, at which rate,
    # and which entry carried it — so every unrealised difference points back
    # at the count that produced it.
    if need("163_fx_revaluation_runs"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS fx_revaluation_runs (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                currency         TEXT    NOT NULL,
                account_code     TEXT,
                counted_amount   REAL    NOT NULL,
                exchange_rate    REAL    NOT NULL,
                book_base        REAL    NOT NULL,
                counted_base     REAL    NOT NULL,
                difference       REAL    NOT NULL,
                journal_entry_id INTEGER REFERENCES journal_entries(id),
                as_of            TEXT    NOT NULL,
                note             TEXT,
                created_at       TEXT    NOT NULL,
                created_by       INTEGER REFERENCES users(id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_fx_runs_asof "
                  "ON fx_revaluation_runs(as_of)")
        done("163_fx_revaluation_runs")

    # The accountant's own mark. Every difference in the system is posted the
    # moment it arises; what an accountant adds at period end is having LOOKED
    # at it. Kept apart from the transactions so signing one off never touches
    # the record that produced it.
    if need("163_fx_reconciliations"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS fx_reconciliations (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                kind           TEXT NOT NULL,        -- realized | unrealized
                ref_id         INTEGER NOT NULL,     -- payment id, or run id
                status         TEXT NOT NULL DEFAULT 'reconciled',
                note           TEXT,
                reconciled_at  TEXT NOT NULL,
                reconciled_by  INTEGER REFERENCES users(id)
            )
        """)
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_fx_recon_ref "
                  "ON fx_reconciliations(kind, ref_id)")
        done("163_fx_reconciliations")

    # ── 159b: the instalment flag starts as it has always behaved ─────────
    # `allow_installments` was added defaulting to 0, which is correct for a
    # new column and wrong as a starting state: before it existed, every
    # customer could be put on a plan. Enforcing the flag without this would
    # quietly withdraw instalments from every customer already on the books.
    #
    # So existing customers are set to the permission they already had. From
    # here it is a real decision: unticking it refuses a plan for that
    # customer, and it only ever changes when somebody changes it.
    if need("159b_installments_backfill"):
        c.execute("UPDATE clients SET allow_installments = 1 "
                  "WHERE COALESCE(allow_installments, 0) = 0")
        done("159b_installments_backfill")

    # ── 171: a purchase can be taken back ────────────────────────────────
    # A purchase received in error had no way out. Archiving hid the row and
    # left the stock on the shelf and the money in the ledger; editing it was
    # refused once received, correctly, because the goods and the entry had
    # already moved. So the only remedy was a hand-typed stock adjustment plus
    # a manual journal, done from memory, with nothing tying the two together.
    # `voided_at` gives a purchase the same reversal an invoice has.
    add_col("171_purchase_void", "purchases", "voided_at",
            "ALTER TABLE purchases ADD COLUMN voided_at TEXT DEFAULT NULL")
    add_col("171a_purchase_void_reason", "purchases", "void_reason",
            "ALTER TABLE purchases ADD COLUMN void_reason TEXT DEFAULT NULL")

    # ── 172: a purchase is a document with LINES ─────────────────────────
    # A supplier invoice covering six products had to be keyed as six separate
    # purchase orders, so the document in the system stopped matching the one
    # on the desk, and a single shipping charge could only be attached to
    # whichever of them the operator picked. A purchase becomes a header with
    # lines — the shape invoices and quotations have always had.
    if need("172_purchase_items"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS purchase_items (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id           INTEGER NOT NULL REFERENCES purchases(id) ON DELETE CASCADE,
                inventory_id          INTEGER REFERENCES inventory(id),
                product_name          TEXT    NOT NULL,
                category              TEXT,
                quantity              REAL    NOT NULL DEFAULT 1,
                unit_cost             REAL    NOT NULL DEFAULT 0,
                -- `discount` (an amount) is what the arithmetic uses;
                -- `discount_pct` only records how it was arrived at. Exactly
                -- the division of labour invoice_items already has.
                discount              REAL    NOT NULL DEFAULT 0,
                discount_pct          REAL,
                tax_rate_id           INTEGER,
                tax_rate              REAL    NOT NULL DEFAULT 0,
                tax_amount            REAL    NOT NULL DEFAULT 0,
                -- pre-tax, net of the line discount, EXCLUDING shipping
                line_total            REAL    NOT NULL DEFAULT 0,
                -- This line's slice of the order's shipping/customs, and what
                -- the goods therefore cost on the shelf. Both are STORED, not
                -- derived: reversing a receipt has to un-blend with exactly the
                -- number the receipt blended in, and recomputing re-runs the
                -- apportionment and re-rounds it. A cent of drift there becomes
                -- a silent gain or loss in inventory.unit_cost.
                additional_cost_share REAL    NOT NULL DEFAULT 0,
                landed_unit_cost      REAL,
                stock_updated         INTEGER NOT NULL DEFAULT 0
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_purchase_items_purchase "
                  "ON purchase_items(purchase_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_purchase_items_inventory "
                  "ON purchase_items(inventory_id)")
        done("172_purchase_items")

    # The document's own totals. The supplier and insights aggregates GROUP BY
    # over `purchases`; joining the lines into those queries would turn
    # COUNT(purchases.id) into a count of LINES — a fan-out that shows up as a
    # wrong figure with nothing failing. They read these columns instead, and
    # exactly one function writes them.
    add_col("172a_purchases_subtotal", "purchases", "subtotal",
            "ALTER TABLE purchases ADD COLUMN subtotal REAL NOT NULL DEFAULT 0")
    add_col("172b_purchases_tax_total", "purchases", "tax_total",
            "ALTER TABLE purchases ADD COLUMN tax_total REAL NOT NULL DEFAULT 0")

    # Every purchase that already exists becomes a one-line purchase.
    if need("172c_purchase_items_backfill"):
        c.execute(_PURCHASE_ITEMS_BACKFILL)
        c.execute(_PURCHASE_TOTALS_BACKFILL)
        done("172c_purchase_items_backfill")

    if need("172d_purchase_layer_refs"):
        for _tbl in ("inventory_lots", "inventory_cost_layers"):
            try:
                c.execute(_layer_ref_sql(_tbl))
            except sqlite3.OperationalError:
                # The table predates this migration on some installs; there is
                # then nothing to re-point.
                pass
        done("172d_purchase_layer_refs")

    # ── 172e: the header stops pretending to be an item ──────────────────
    # Every reader now works from `purchase_items` and from the header totals.
    # These eight columns are what a purchase used to be, and leaving them
    # would be the worst of the options: `SELECT p.*` ships them into the API
    # and the Excel export, so a reader anybody forgot goes on quietly
    # returning the roll-up of a document rather than a fact about it.
    # Dropping makes such a reader raise instead, which is loud, immediate and
    # findable. Nulling would have been worse still -- SUM(NULL * NULL) is 0,
    # and money silently disappearing beats no error every time.
    if need("172e_drop_purchase_line_cols"):
        for _col in ("inventory_id", "product_name", "category", "quantity",
                     "unit_cost", "tax_rate_id", "tax_rate", "tax_amount"):
            try:
                c.execute(f"ALTER TABLE purchases DROP COLUMN {_col}")
            except sqlite3.OperationalError:
                # SQLite gained DROP COLUMN in 3.35; older builds, and installs
                # that never had the column, are both harmless no-ops. Same
                # idiom as 083_drop_invoice_writeoff.
                pass
        done("172e_drop_purchase_line_cols")

    # ── 173: a corrected till sale points back at the one it replaced ─────
    # An amended sale is not a return and not a fresh sale: the goods went
    # back, the money was walked back, and a corrected sale was rung in the
    # same breath. Without the link the two rows sit side by side in the
    # sales list looking like two sales, and the drawer looks like it took
    # both. This is what lets a reader tell the pair apart from a genuine
    # repeat purchase.
    add_col("173_pos_sale_amended_from", "pos_sales", "amended_from",
            "ALTER TABLE pos_sales ADD COLUMN amended_from INTEGER "
            "REFERENCES pos_sales(id)")

    # ── 174: paying for a purchase is its own event ──────────────────────
    # Receiving and paying were one ladder — Ordered, Received, Paid — so the
    # only way to record money was to say the goods had arrived. Pre-ordered
    # stock, paid up front and delivered weeks later, could not be entered
    # without booking stock that was still at the supplier.
    #
    # They are two independent facts, and a purchase can now take any number of
    # payments: a deposit on order, the balance on delivery. `status` stays on
    # the row as a computed LABEL so every existing filter, statistic, export
    # and approval rule keeps reading what it always read.
    if need("174_purchase_payments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS purchase_payments (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id   INTEGER NOT NULL REFERENCES purchases(id) ON DELETE CASCADE,
                -- Base (functional) currency, like every other money column.
                -- The three below record what was actually handed over.
                amount        REAL    NOT NULL,
                paid_currency TEXT    NOT NULL DEFAULT 'USD',
                paid_amount   REAL,
                exchange_rate REAL,
                method        TEXT    DEFAULT 'Cash',
                bank_account_id INTEGER,
                note          TEXT,
                paid_at       TEXT    NOT NULL,
                created_at    TEXT    NOT NULL,
                created_by    INTEGER,
                voided_at     TEXT,
                void_reason   TEXT,
                -- Which account this payment was posted AGAINST, decided by
                -- whether the goods had arrived yet: 'advance' debited 1250,
                -- 'payable' debited 2000, 'folded' posted nothing of its own.
                -- Stored rather than re-derived because a purchase restated
                -- months later must relieve the advances it actually took and
                -- leave the post-receipt settlements alone; recomputing from
                -- today's received_at would count every payment as an advance
                -- and credit a payable that nothing settles.
                applied_as    TEXT NOT NULL DEFAULT 'advance',
                -- 1 for the rows the migration below invented from the old
                -- single `paid_at` stamp. Their money is already inside the
                -- purchase's own journal entry, posted when the purchase was
                -- marked Paid under the old model, so they must never get an
                -- entry of their own and must never be counted as an advance.
                -- Without this a restatement of a historical purchase would
                -- credit a payable that nothing ever settles.
                folded_into_purchase INTEGER NOT NULL DEFAULT 0
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_purchase_payments_purchase "
                  "ON purchase_payments(purchase_id)")
        done("174_purchase_payments")

    # Denormalised for the same reason `subtotal` is: the supplier and insights
    # aggregates GROUP BY over `purchases`, and joining payments into them would
    # turn COUNT(purchases.id) into a count of PAYMENTS. One function writes it.
    add_col("174a_purchases_paid_total", "purchases", "paid_total",
            "ALTER TABLE purchases ADD COLUMN paid_total REAL NOT NULL DEFAULT 0")

    if need("174b_account_1250"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES (?,?,?,?,?,1,1,?)",
            ("1250", "Advances to Suppliers", "Asset", "Current Asset", "debit", _ts),
        )
        c.execute("INSERT OR IGNORE INTO account_roles (role, code) VALUES (?,?)",
                  ("supplier_advance", "1250"))
        done("174b_account_1250")

    # Every purchase already marked Paid becomes one payment for its full value,
    # so `paid_total` is right from the first request and the history reads the
    # same way new purchases will.
    if need("174c_purchase_payments_backfill"):
        c.execute(_PURCHASE_RECEIVED_AT_BACKFILL)
        c.execute(_PURCHASE_PAYMENTS_BACKFILL)
        c.execute(_PURCHASE_PAID_TOTAL_BACKFILL)
        done("174c_purchase_payments_backfill")

    # ── 175: a service job is attended by PEOPLE, not by a login ─────────
    # `service_jobs.assigned_to` points at users(id), so only somebody with an
    # account could be recorded as having done the work. Field technicians
    # normally have no account, and the picker offered every user in the system
    # with no way to tell a technician from an accountant. `hr_employees`
    # already holds the right people — including a "Technician" job title — and
    # a job commonly takes more than one of them, which one column cannot say.
    #
    # `assigned_to` is deliberately NOT dropped, against the precedent set by
    # 172e. Nothing can be carried across: employees are linked to logins by
    # hr_employees.user_id and on the tenant this was checked against NONE of
    # them had one, so a backfill would preserve nothing while destroying the
    # assignments that do exist. It stays as read-only history — never written
    # again, still readable on jobs raised before this — because losing the
    # record of who did the work is worse than a column that no longer moves.
    if need("175_service_job_technicians"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS service_job_technicians (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id      INTEGER NOT NULL REFERENCES service_jobs(id) ON DELETE CASCADE,
                employee_id INTEGER NOT NULL REFERENCES hr_employees(id),
                created_at  TEXT    NOT NULL,
                -- The count IS the product here. Without this, one person added
                -- to a job twice inflates their month and nothing fails.
                UNIQUE (job_id, employee_id)
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sjt_job "
                  "ON service_job_technicians(job_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sjt_employee "
                  "ON service_job_technicians(employee_id)")
        done("175_service_job_technicians")

    # ── 176: who goes out on service calls ───────────────────────────────
    # A technician is staff who works INSIDE the company and goes out on demand,
    # so the useful month-end view is both halves together: days at work, and
    # services attended. The report could not show the first half at all, and it
    # listed only people who completed a job in the period — so a technician who
    # spent the month in the workshop vanished, which is exactly the case worth
    # noticing.
    #
    # The flag decides who the REPORT lists, never who may be assigned: anyone
    # can be sent on a call, and narrowing the picker would leave a fresh tenant
    # unable to assign a soul until somebody had ticked boxes.
    add_col("176_employee_field_staff", "hr_employees", "is_field_staff",
            "ALTER TABLE hr_employees ADD COLUMN is_field_staff INTEGER NOT NULL DEFAULT 0")

    # Seeded from evidence rather than from a guess: anybody who has actually
    # attended a service job is field staff. Matching on `job_title` would have
    # been the obvious shortcut and is wrong — it is free text the customer
    # types, and it is not necessarily in English.
    if need("176a_field_staff_backfill"):
        try:
            c.execute(_FIELD_STAFF_BACKFILL)
        except sqlite3.OperationalError:
            # No crew table yet on an install part-way through the upgrade;
            # 175 creates it, and there is then nothing to seed from.
            pass
        done("176a_field_staff_backfill")

    # ── 177: the fingerprint terminal that reports punches ────────────────
    # A ZKTeco clock sits on the customer's LAN and the ERP is in the cloud, so
    # nothing can be pulled from this side — a small agent at the site pushes
    # to us instead. That agent is a machine, which makes this the first
    # credential in the system that does not belong to a person.
    #
    # `serial_number` is printed on the box and readable by anyone standing in
    # the room: it identifies a device, it never authenticates one. Only
    # `token_hash` does that, and the plaintext is shown once at issue and is
    # not recoverable afterwards — the same shape as document_shares.
    if need("177_time_devices"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS time_devices (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT    NOT NULL,
                serial_number TEXT,
                branch_id     INTEGER REFERENCES warehouses(id),
                token_hash    TEXT    NOT NULL UNIQUE,
                token_prefix  TEXT,
                last_seen_at  TEXT,
                last_punch_at TEXT,
                agent_version TEXT,
                -- The rate-limit window lives on the row rather than in a
                -- table of its own: one device is one caller, so the counter
                -- has nowhere else it needs to be.
                window_started_at TEXT,
                window_count  INTEGER NOT NULL DEFAULT 0,
                revoked_at    TEXT,
                created_by    INTEGER REFERENCES users(id),
                created_at    TEXT    NOT NULL,
                updated_at    TEXT
            )""")
        done("177_time_devices")

    # ── 178: the raw punch log ───────────────────────────────────────────
    # Kept apart from hr_attendance and never edited: this is what the reader
    # actually saw, and every derived figure has to stay re-derivable from it
    # after somebody corrects a schedule.
    #
    # `local_date` is the calendar date of `punched_at`, for indexing only. The
    # BUSINESS day is decided at derivation time from the employee's schedule —
    # a night shift's 03:40 belongs to the day before — and freezing it here
    # would mean a corrected schedule could no longer fix a recorded punch.
    if need("178_time_punches"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS time_punches (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id      INTEGER NOT NULL REFERENCES time_devices(id),
                device_user_id TEXT    NOT NULL,
                -- Nullable on purpose. A finger is enrolled on the terminal
                -- before anyone in the ERP says who it belongs to, so a punch
                -- that maps to nobody must still be kept rather than dropped.
                employee_id    INTEGER REFERENCES hr_employees(id),
                punched_at     TEXT    NOT NULL,
                local_date     TEXT    NOT NULL,
                -- Stored, not trusted: the terminal fills these in only if
                -- somebody configured its IN/OUT keys. Keeping them means the
                -- pairing rule can be tightened later without re-collecting a
                -- month of punches.
                direction      TEXT,
                raw_punch      INTEGER,
                raw_status     INTEGER,
                source         TEXT    NOT NULL DEFAULT 'device',
                received_at    TEXT    NOT NULL,
                created_at     TEXT    NOT NULL,
                -- One finger, one reader, one second is one event. This is
                -- what makes a re-sent batch harmless: the agent deliberately
                -- replays an overlapping window after any crash, so ingest has
                -- to absorb the repeat silently rather than reject it the way
                -- invoice_payments rejects a double-clicked payment.
                UNIQUE (device_id, device_user_id, punched_at)
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_time_punches_emp_date "
                  "ON time_punches(employee_id, local_date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_time_punches_device "
                  "ON time_punches(device_id, punched_at)")
        done("178_time_punches")

    # ── 179: which enrolment number is which employee ────────────────────
    # A link table rather than a column on hr_employees, because the enrolment
    # id belongs to the DEVICE, not to the person. It is a small number keyed
    # in at the terminal, and two sites each starting at 1 is the normal case —
    # a tenant-unique column would quietly pay one site's hours to the other
    # site's employee 5, which is the worst thing this feature could do.
    #
    # It also has to be able to say "the device reports user 7 and nobody has
    # claimed it", which is the entire onboarding screen and which a column on
    # hr_employees has nowhere to put.
    if need("179_time_device_users"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS time_device_users (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id      INTEGER NOT NULL REFERENCES time_devices(id),
                device_user_id TEXT    NOT NULL,
                employee_id    INTEGER REFERENCES hr_employees(id),
                device_name    TEXT,
                created_at     TEXT    NOT NULL,
                updated_at     TEXT,
                UNIQUE (device_id, device_user_id)
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_tdu_employee "
                  "ON time_device_users(employee_id)")
        done("179_time_device_users")

    # ── 180: what a normal working day is ────────────────────────────────
    # Punch times mean nothing without it: Late needs a start time and a grace
    # period, Half-day needs a threshold, and Absent needs to know which days
    # are working days at all.
    #
    # A table rather than settings keys. `SettingsUpdate` forbids unknown
    # fields, so nine settings would cost nine entries in three separate
    # places, and they still could not express a second (night) schedule for
    # the employees who need one.
    #
    # No default row is seeded. A migration that INSERTs is a migration that
    # can insert twice, and the Postgres half of this runs on every boot;
    # derivation falls back to module constants when no default row exists,
    # which is the same "opt-in, all zero" shape _payroll_settings already has.
    if need("180_work_schedules"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS work_schedules (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                name               TEXT    NOT NULL,
                is_default         INTEGER NOT NULL DEFAULT 0,
                start_time         TEXT    NOT NULL DEFAULT '08:00',
                end_time           TEXT    NOT NULL DEFAULT '17:00',
                break_minutes      INTEGER NOT NULL DEFAULT 0,
                grace_minutes      INTEGER NOT NULL DEFAULT 15,
                min_hours_full_day REAL    NOT NULL DEFAULT 6,
                -- ISO weekday numbers, Monday = 1. Text rather than a bitmask
                -- so the stored value is readable in a database browser.
                workdays           TEXT    NOT NULL DEFAULT '1,2,3,4,5',
                crosses_midnight   INTEGER NOT NULL DEFAULT 0,
                archived_at        TEXT,
                created_at         TEXT    NOT NULL,
                updated_at         TEXT
            )""")
        done("180_work_schedules")

    # NULL means "the company default", so nobody has to be assigned a
    # schedule for the feature to work on day one.
    add_col("180a_employee_schedule", "hr_employees", "work_schedule_id",
            "ALTER TABLE hr_employees ADD COLUMN work_schedule_id INTEGER "
            "REFERENCES work_schedules(id)")

    # ── 181: a row remembers who wrote it ────────────────────────────────
    # hr_attendance is UNIQUE(employee_id, date), so a derived day and a typed
    # day compete for the same row. `source` is the whole safety property of
    # this feature: the clock may only write rows the clock owns.
    #
    # It DEFAULTS to 'manual', which is why there is no backfill here and no
    # marker guard needed. Every row that already exists is protected by the
    # default, and so is every row written by any code path that never learns
    # the clock exists.
    add_col("181a_attendance_source", "hr_attendance", "source",
            "ALTER TABLE hr_attendance ADD COLUMN source TEXT NOT NULL "
            "DEFAULT 'manual'")

    # What the clock saw, kept beside whatever the row ends up saying. Nothing
    # in payroll or in the reports reads these four: they exist so the screen
    # can show "you typed 8, the clock says 7.5", which is what makes the
    # automation trustworthy rather than merely automatic.
    add_col("181b_attendance_first_in", "hr_attendance", "first_in",
            "ALTER TABLE hr_attendance ADD COLUMN first_in TEXT")
    add_col("181c_attendance_last_out", "hr_attendance", "last_out",
            "ALTER TABLE hr_attendance ADD COLUMN last_out TEXT")
    add_col("181d_attendance_device_hours", "hr_attendance", "device_hours",
            "ALTER TABLE hr_attendance ADD COLUMN device_hours REAL")
    add_col("181e_attendance_punch_count", "hr_attendance", "punch_count",
            "ALTER TABLE hr_attendance ADD COLUMN punch_count INTEGER NOT NULL "
            "DEFAULT 0")
    # Set when the day cannot be read confidently — an odd number of punches,
    # a missing check-out. Derivation never guesses an end time to make the
    # arithmetic come out: inventing an out-punch invents hours, and for an
    # hourly employee hours are money.
    add_col("181f_attendance_needs_review", "hr_attendance", "needs_review",
            "ALTER TABLE hr_attendance ADD COLUMN needs_review INTEGER NOT NULL "
            "DEFAULT 0")

    # ── 182: the columns the dashboard filters by, on every load ─────
    # Six unbounded tables, every one of them filtered by a date range and
    # none of them indexed on the column the range is over. Nothing is slow
    # at three tenants; these exist so that stays true as the tables grow,
    # and they are what makes the sargable rewrite of dashboard.py worth
    # doing --- a half-open range over an unindexed column is still a scan.
    #
    # The columns are TEXT holding ISO-8601, which sorts lexicographically,
    # so a plain btree serves `>= ? AND < ?` correctly on both backends.
    #
    # Additive and instantly revertible: an index changes no answer, only
    # the plan, and DROP INDEX takes no lock worth worrying about.
    if need("182_dashboard_range_indexes"):
        c.execute("CREATE INDEX IF NOT EXISTS idx_pos_sales_created "
                  "ON pos_sales(created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_invoices_created "
                  "ON invoices(created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_invoices_due_date "
                  "ON invoices(due_date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_date "
                  "ON expenses(date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_invoice_payments_paid_at "
                  "ON invoice_payments(paid_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_stock_movements_created "
                  "ON stock_movements(created_at)")
        done("182_dashboard_range_indexes")

    # ── 183: purchases from abroad are a different kind of purchase ──────
    # Two columns and a permission. The supplier carries the master flag; the
    # purchase snapshots it at creation, because `purchases.supplier` is free
    # text and `supplier_id` is not written on create, so nothing could be
    # derived from the supplier record later. Both DEFAULT to today's
    # behaviour --- every existing row is local --- which is why there is no
    # backfill here and no marker guard needed for the columns.
    add_col("183a_supplier_is_foreign", "suppliers", "is_foreign",
            "ALTER TABLE suppliers ADD COLUMN is_foreign INTEGER NOT NULL "
            "DEFAULT 0")
    add_col("183b_purchase_origin", "purchases", "origin",
            "ALTER TABLE purchases ADD COLUMN origin TEXT NOT NULL "
            "DEFAULT 'local'")

    # The grant. Today anyone with purchases.create can create ANY purchase,
    # and a deploy must not take that away. So every role gets
    # foreign_purchases with exactly the flags it already holds on purchases
    # --- not a fixed role list. The feature ships as a no-op and becomes a
    # restriction only when an admin unticks it for a role.
    if need("183c_foreign_purchases_capability"):
        c.execute(
            "INSERT INTO role_permissions "
            "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
            "SELECT role_id, 'foreign_purchases', "
            "       can_view, can_create, can_edit, can_delete, can_approve "
            "  FROM role_permissions WHERE module = 'purchases' "
            "ON CONFLICT(role_id, module) DO NOTHING")
        done("183c_foreign_purchases_capability")

    # ── 184: what an employee's pay is made of ───────────────────────────
    # Seven facts about the person, each defaulting to "nothing" so that a
    # tenant that fills none of them in gets payroll lines identical to today.
    # A run then derives transport, the attendance bonus and the late
    # deduction from the attendance the clock recorded, instead of somebody
    # typing them onto every line at month end.
    #
    #   commute_km         km from home, one way; transport = km x rate x days
    #   overtime_rate      amount per overtime hour; NULL = today's fallback
    #   late_deduction     per late day; NULL = company default
    #   attendance_bonus   paid only for a month with no Late and no Absent
    #   insurance_*        fixed monthly amounts (employee share is deducted,
    #                      employer share is a cost and never touches net)
    #   nssf_exempt        not registered with the fund: skip the percentages
    add_col("184a_employee_commute_km", "hr_employees", "commute_km",
            "ALTER TABLE hr_employees ADD COLUMN commute_km REAL NOT NULL DEFAULT 0")
    add_col("184b_employee_overtime_rate", "hr_employees", "overtime_rate",
            "ALTER TABLE hr_employees ADD COLUMN overtime_rate REAL")
    add_col("184c_employee_late_deduction", "hr_employees", "late_deduction",
            "ALTER TABLE hr_employees ADD COLUMN late_deduction REAL")
    add_col("184d_employee_attendance_bonus", "hr_employees", "attendance_bonus",
            "ALTER TABLE hr_employees ADD COLUMN attendance_bonus REAL NOT NULL DEFAULT 0")
    add_col("184e_employee_insurance_emp", "hr_employees", "insurance_employee",
            "ALTER TABLE hr_employees ADD COLUMN insurance_employee REAL NOT NULL DEFAULT 0")
    add_col("184f_employee_insurance_er", "hr_employees", "insurance_employer",
            "ALTER TABLE hr_employees ADD COLUMN insurance_employer REAL NOT NULL DEFAULT 0")
    add_col("184g_employee_nssf_exempt", "hr_employees", "nssf_exempt",
            "ALTER TABLE hr_employees ADD COLUMN nssf_exempt INTEGER NOT NULL DEFAULT 0")

    # The line carries a SNAPSHOT of every derived figure, so a payslip stays
    # true after the employee record or the company rate changes.
    add_col("184h_line_attended_days", "hr_payroll_lines", "attended_days",
            "ALTER TABLE hr_payroll_lines ADD COLUMN attended_days INTEGER NOT NULL DEFAULT 0")
    add_col("184i_line_late_days", "hr_payroll_lines", "late_days",
            "ALTER TABLE hr_payroll_lines ADD COLUMN late_days INTEGER NOT NULL DEFAULT 0")
    add_col("184j_line_transport", "hr_payroll_lines", "transport_allowance",
            "ALTER TABLE hr_payroll_lines ADD COLUMN transport_allowance REAL NOT NULL DEFAULT 0")
    add_col("184k_line_attendance_bonus", "hr_payroll_lines", "attendance_bonus",
            "ALTER TABLE hr_payroll_lines ADD COLUMN attendance_bonus REAL NOT NULL DEFAULT 0")
    add_col("184l_line_late_deduction", "hr_payroll_lines", "late_deduction",
            "ALTER TABLE hr_payroll_lines ADD COLUMN late_deduction REAL NOT NULL DEFAULT 0")
    add_col("184m_line_insurance_emp", "hr_payroll_lines", "insurance_employee",
            "ALTER TABLE hr_payroll_lines ADD COLUMN insurance_employee REAL NOT NULL DEFAULT 0")
    add_col("184n_line_insurance_er", "hr_payroll_lines", "insurance_employer",
            "ALTER TABLE hr_payroll_lines ADD COLUMN insurance_employer REAL NOT NULL DEFAULT 0")
    add_col("184o_line_advance_recovery", "hr_payroll_lines", "advance_recovery",
            "ALTER TABLE hr_payroll_lines ADD COLUMN advance_recovery REAL NOT NULL DEFAULT 0")
    add_col("184p_line_nssf_exempt", "hr_payroll_lines", "nssf_exempt",
            "ALTER TABLE hr_payroll_lines ADD COLUMN nssf_exempt INTEGER NOT NULL DEFAULT 0")

    # ── 185: money handed to an employee before payday ────────────────────
    # An advance is an asset --- money the person owes back --- not an
    # expense. It is recovered in full by the next payroll run, and only
    # marked recovered when that run is PAID: a draft can be cancelled and
    # must leave the advance open.
    if need("185_salary_advances"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS hr_salary_advances (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id         INTEGER NOT NULL REFERENCES hr_employees(id),
                amount              REAL    NOT NULL,
                currency            TEXT    NOT NULL DEFAULT 'USD',
                paid_at             TEXT    NOT NULL,
                payment_method      TEXT,
                bank_account_id     INTEGER,
                note                TEXT,
                status              TEXT    NOT NULL DEFAULT 'open',
                recovered_in_run_id INTEGER REFERENCES hr_payroll_runs(id),
                created_by          INTEGER,
                created_at          TEXT    NOT NULL,
                voided_at           TEXT,
                void_reason         TEXT
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_salary_advances_emp "
                  "ON hr_salary_advances(employee_id, status)")
        done("185_salary_advances")

    # The account the advance sits in. Same shape as 174b (1250 Advances to
    # Suppliers). A tenant on the Lebanese chart gets the matching account
    # from chart_lebanon.ensure_current at the end of this pass.
    if need("185b_account_1260"):
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "INSERT OR IGNORE INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES (?,?,?,?,?,1,1,?)",
            ("1260", "Advances to Employees", "Asset", "Current Asset", "debit", _ts),
        )
        c.execute("INSERT OR IGNORE INTO account_roles (role, code) VALUES (?,?)",
                  ("employee_advance", "1260"))
        done("185b_account_1260")

    # ── 187: a working day that differs by weekday, and a Saturday rota ────
    # A schedule had one start and one end for every day it covered, so a
    # company whose Saturday finishes at one either marked every Saturday a
    # Half-day or left Saturday off the schedule and never checked it.
    # `day_overrides` is JSON keyed by ISO weekday: {"6": {"start_time":
    # "09:00", "end_time": "13:00"}}. NULL = the week's hours every day.
    add_col("187a_schedule_day_overrides", "work_schedules", "day_overrides",
            "ALTER TABLE work_schedules ADD COLUMN day_overrides TEXT")
    # Who works which Saturday: NULL = the schedule decides; 'all', 'none', or
    # 'alternate' with an anchor Saturday the person works. Two groups on
    # alternate Saturdays are two anchors a week apart.
    add_col("187b_employee_saturday_rota", "hr_employees", "saturday_rota",
            "ALTER TABLE hr_employees ADD COLUMN saturday_rota TEXT")
    add_col("187c_employee_rota_anchor", "hr_employees", "saturday_rota_anchor",
            "ALTER TABLE hr_employees ADD COLUMN saturday_rota_anchor TEXT")

    # ── 197: a customer payment can be voided ────────────────────────────
    # Voiding takes every slice of it off the invoices it reached (each with
    # its ledger reversal) and keeps the record, marked, so the history and
    # any receipt already handed over still say what happened.
    add_col("197a_customer_payments_voided_at", "customer_payments", "voided_at",
            "ALTER TABLE customer_payments ADD COLUMN voided_at TEXT")
    add_col("197b_customer_payments_voided_by", "customer_payments", "voided_by",
            "ALTER TABLE customer_payments ADD COLUMN voided_by INTEGER")
    add_col("197c_customer_payments_void_reason", "customer_payments", "void_reason",
            "ALTER TABLE customer_payments ADD COLUMN void_reason TEXT")

    # ── 196: an invoice that takes its goods out of stock ────────────────
    # Off by default: an ordinary invoice bills, and stock is moved by the
    # till, deliveries or adjustments. When an invoice is set to take its
    # stock lines out, the header records when and from where, and each line
    # how much left and at what cost --- the cost a void or a credit note puts
    # them back at.
    add_col("196a_invoices_stock_deducted_at", "invoices", "stock_deducted_at",
            "ALTER TABLE invoices ADD COLUMN stock_deducted_at TEXT")
    add_col("196b_invoices_stock_warehouse_id", "invoices", "stock_warehouse_id",
            "ALTER TABLE invoices ADD COLUMN stock_warehouse_id INTEGER")
    add_col("196c_invoice_items_stock_quantity", "invoice_items", "stock_quantity",
            "ALTER TABLE invoice_items ADD COLUMN stock_quantity REAL NOT NULL DEFAULT 0")
    add_col("196d_invoice_items_stock_unit_cost", "invoice_items", "stock_unit_cost",
            "ALTER TABLE invoice_items ADD COLUMN stock_unit_cost REAL NOT NULL DEFAULT 0")

    # ── 195: returns --- credit notes to customers, debit notes to suppliers ─
    # A return is its own numbered document against the invoice or purchase it
    # reverses, line by line and for part of a quantity. The part that cancels
    # what is still owed is applied to the document as a non-cash settlement
    # row (method 'Credit note' / 'Debit note'), so every balance, status and
    # statement already reads it; the rest is refunded or held as credit for
    # the customer or supplier. See returns.py for the accounting.
    if need("195a_returns_tables"):
        for _stmt in """
            CREATE TABLE IF NOT EXISTS sales_returns (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                return_number      TEXT,
                invoice_id         INTEGER NOT NULL,
                client_id          INTEGER,
                branch_id          INTEGER,
                return_date        TEXT    NOT NULL,
                reason             TEXT,
                subtotal           REAL    NOT NULL DEFAULT 0,
                tax_total          REAL    NOT NULL DEFAULT 0,
                total              REAL    NOT NULL DEFAULT 0,
                applied_to_invoice REAL    NOT NULL DEFAULT 0,
                refunded           REAL    NOT NULL DEFAULT 0,
                credited           REAL    NOT NULL DEFAULT 0,
                refund_method      TEXT,
                bank_account_id    INTEGER,
                cash_drawer_id     INTEGER,
                invoice_payment_id INTEGER,
                restock_value      REAL    NOT NULL DEFAULT 0,
                writeoff_value     REAL    NOT NULL DEFAULT 0,
                created_by         INTEGER,
                created_at         TEXT    NOT NULL,
                voided_at          TEXT,
                void_reason        TEXT)
            ;;
            CREATE TABLE IF NOT EXISTS sales_return_items (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                return_id       INTEGER NOT NULL,
                invoice_item_id INTEGER,
                inventory_id    INTEGER,
                name            TEXT    NOT NULL,
                unit            TEXT,
                quantity        REAL    NOT NULL,
                unit_net        REAL    NOT NULL DEFAULT 0,
                net             REAL    NOT NULL DEFAULT 0,
                tax_amount      REAL    NOT NULL DEFAULT 0,
                condition       TEXT    NOT NULL DEFAULT 'none',
                stock_quantity  REAL    NOT NULL DEFAULT 0,
                unit_cost       REAL    NOT NULL DEFAULT 0)
            ;;
            CREATE TABLE IF NOT EXISTS purchase_returns (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                return_number       TEXT,
                purchase_id         INTEGER NOT NULL,
                supplier            TEXT,
                supplier_id         INTEGER,
                warehouse_id        INTEGER,
                return_date         TEXT    NOT NULL,
                reason              TEXT,
                subtotal            REAL    NOT NULL DEFAULT 0,
                tax_total           REAL    NOT NULL DEFAULT 0,
                total               REAL    NOT NULL DEFAULT 0,
                applied_to_purchase REAL    NOT NULL DEFAULT 0,
                refunded            REAL    NOT NULL DEFAULT 0,
                credited            REAL    NOT NULL DEFAULT 0,
                refund_method       TEXT,
                bank_account_id     INTEGER,
                purchase_payment_id INTEGER,
                inventory_value     REAL    NOT NULL DEFAULT 0,
                unrecovered_cost    REAL    NOT NULL DEFAULT 0,
                created_by          INTEGER,
                created_at          TEXT    NOT NULL,
                voided_at           TEXT,
                void_reason         TEXT)
            ;;
            CREATE TABLE IF NOT EXISTS purchase_return_items (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                return_id        INTEGER NOT NULL,
                purchase_item_id INTEGER,
                inventory_id     INTEGER,
                name             TEXT    NOT NULL,
                quantity         REAL    NOT NULL,
                unit_price       REAL    NOT NULL DEFAULT 0,
                net              REAL    NOT NULL DEFAULT 0,
                tax_amount       REAL    NOT NULL DEFAULT 0,
                landed_unit_cost REAL    NOT NULL DEFAULT 0)
            ;;
            CREATE TABLE IF NOT EXISTS customer_credits (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id   INTEGER NOT NULL,
                amount      REAL    NOT NULL,
                source_type TEXT    NOT NULL,
                source_id   INTEGER,
                note        TEXT,
                created_by  INTEGER,
                created_at  TEXT    NOT NULL)
            ;;
            CREATE TABLE IF NOT EXISTS supplier_credits (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier    TEXT    NOT NULL,
                supplier_id INTEGER,
                amount      REAL    NOT NULL,
                source_type TEXT    NOT NULL,
                source_id   INTEGER,
                note        TEXT,
                created_by  INTEGER,
                created_at  TEXT    NOT NULL)
            ;;
            CREATE INDEX IF NOT EXISTS idx_sales_returns_invoice ON sales_returns(invoice_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_sales_return_items_return ON sales_return_items(return_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_purchase_returns_purchase ON purchase_returns(purchase_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_purchase_return_items_return ON purchase_return_items(return_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_customer_credits_client ON customer_credits(client_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_supplier_credits_supplier ON supplier_credits(supplier_id)
""".split(";;"):
            if _stmt.strip():
                c.execute(_stmt)
        done("195a_returns_tables")
    if need("195b_returns_accounts"):
        # Customer credit held for them, and goods written off as damaged. The
        # Lebanese chart points these roles at its own accounts (4191, 661);
        # these default-chart rows are retired there by reconcile_active.
        _ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        for _code, _name, _type, _sub, _nb in (
                ("2410", "Customer Credit Balances", "Liability", "Current Liability", "credit"),
                ("6940", "Inventory Write-offs", "Expense", "Other Expense", "debit")):
            c.execute(
                "INSERT OR IGNORE INTO chart_of_accounts "
                "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
                "VALUES (?,?,?,?,?,1,1,?)", (_code, _name, _type, _sub, _nb, _ts))
        for _role, _code in (("customer_credit", "2410"), ("stock_loss", "6940")):
            c.execute("INSERT OR IGNORE INTO account_roles (role, code) VALUES (?,?)",
                      (_role, _code))
        done("195b_returns_accounts")
    if need("195c_returns_permission"):
        # Whoever handles invoices handles their returns, until the role
        # editor says otherwise. Marker-guarded: unticking it sticks.
        c.execute(
            "INSERT INTO role_permissions "
            "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
            "SELECT role_id, 'returns', can_view, can_create, can_edit, can_delete, can_approve "
            "  FROM role_permissions WHERE module = 'invoices' "
            "ON CONFLICT(role_id, module) DO NOTHING")
        done("195c_returns_permission")

    # ── 194: expenses that are owed, and paid off over time ──────────────
    # An expense was always money already gone: recording it credited cash or
    # the bank. A debt, a bill on credit or one paid in instalments had nowhere
    # to go. `on_credit` marks one recorded as owed --- its ledger entry credits
    # Accounts Payable instead --- and `expense_payments` records each payment
    # against it, the way purchase_payments does for a purchase. `paid_total`
    # is derived from those rows (see routers/finance._recalc_expense_paid) and
    # is meaningful only when `on_credit` is 1; every older expense stays a
    # fully-paid one, exactly as it was posted.
    add_col("194a_expenses_on_credit", "expenses", "on_credit",
            "ALTER TABLE expenses ADD COLUMN on_credit INTEGER NOT NULL DEFAULT 0")
    add_col("194b_expenses_paid_total", "expenses", "paid_total",
            "ALTER TABLE expenses ADD COLUMN paid_total REAL NOT NULL DEFAULT 0")
    add_col("194c_expenses_payee", "expenses", "payee",
            "ALTER TABLE expenses ADD COLUMN payee TEXT")
    add_col("194d_expenses_due_date", "expenses", "due_date",
            "ALTER TABLE expenses ADD COLUMN due_date TEXT")
    if need("194e_expense_payments"):
        c.execute("""
            CREATE TABLE IF NOT EXISTS expense_payments (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                expense_id      INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
                amount          REAL    NOT NULL,
                method          TEXT    DEFAULT 'Cash',
                bank_account_id INTEGER,
                cash_drawer_id  INTEGER,
                note            TEXT,
                paid_at         TEXT    NOT NULL,
                created_at      TEXT    NOT NULL,
                created_by      INTEGER,
                voided_at       TEXT,
                void_reason     TEXT
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expense_payments_expense "
                  "ON expense_payments(expense_id)")
        done("194e_expense_payments")

    # ── 193: what a line's quantity counts (kg, pcs, m) ─────────────────
    # Stored on the line --- the unit it was sold in --- and filled from the
    # stock item when the line is picked from stock (line_items.unit_for).
    add_col("193a_invoice_items_unit", "invoice_items", "unit",
            "ALTER TABLE invoice_items ADD COLUMN unit TEXT")
    add_col("193b_quotation_items_unit", "quotation_items", "unit",
            "ALTER TABLE quotation_items ADD COLUMN unit TEXT")

    # ── 192: a discount on the whole invoice or quotation ────────────────
    # Type and value as entered, the total it took off (base and the
    # document's own currency), and each line's share of it --- see
    # doc_discount.py for why the share is stored on the line.
    add_col("192a_invoices_discount_type", "invoices", "discount_type",
            "ALTER TABLE invoices ADD COLUMN discount_type TEXT")
    add_col("192b_invoices_discount_value", "invoices", "discount_value",
            "ALTER TABLE invoices ADD COLUMN discount_value REAL")
    add_col("192c_invoices_discount_total", "invoices", "discount_total",
            "ALTER TABLE invoices ADD COLUMN discount_total REAL NOT NULL DEFAULT 0")
    add_col("192d_invoices_txn_discount_total", "invoices", "txn_discount_total",
            "ALTER TABLE invoices ADD COLUMN txn_discount_total REAL NOT NULL DEFAULT 0")
    add_col("192e_quotations_discount_type", "quotations", "discount_type",
            "ALTER TABLE quotations ADD COLUMN discount_type TEXT")
    add_col("192f_quotations_discount_value", "quotations", "discount_value",
            "ALTER TABLE quotations ADD COLUMN discount_value REAL")
    add_col("192g_quotations_discount_total", "quotations", "discount_total",
            "ALTER TABLE quotations ADD COLUMN discount_total REAL NOT NULL DEFAULT 0")
    add_col("192h_quotations_txn_discount_total", "quotations", "txn_discount_total",
            "ALTER TABLE quotations ADD COLUMN txn_discount_total REAL NOT NULL DEFAULT 0")
    add_col("192i_invoice_items_doc_discount", "invoice_items", "doc_discount",
            "ALTER TABLE invoice_items ADD COLUMN doc_discount REAL NOT NULL DEFAULT 0")
    add_col("192j_quotation_items_doc_discount", "quotation_items", "doc_discount",
            "ALTER TABLE quotation_items ADD COLUMN doc_discount REAL NOT NULL DEFAULT 0")

    # ── 191: who may read the Profit Summary ────────────────────────────────
    # The owner, and every role that can already open Accounting: those roles
    # see the income statement, so the summary tells them nothing new. Nobody
    # else until someone ticks it in the role editor. Marker-guarded so an
    # owner who later unticks it is not re-granted on the next boot.
    if need("191_profit_report_capability"):
        c.execute(
            "INSERT INTO role_permissions "
            "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
            "SELECT DISTINCT r.id, 'profit_report', 1, 0, 0, 0, 0 FROM roles r "
            " LEFT JOIN role_permissions rp ON rp.role_id = r.id AND rp.module = 'accounting' "
            " WHERE r.name = 'Business Owner' OR rp.can_view = 1 "
            "ON CONFLICT(role_id, module) DO NOTHING")
        done("191_profit_report_capability")

    # ── 190: an employee can be paid on their own, before the run ─────────
    # Each payroll line records when, how and by whom it was paid, so paying
    # one employee and later the rest of the run can never pay anyone twice.
    add_col("190a_payroll_line_paid_at", "hr_payroll_lines", "paid_at",
            "ALTER TABLE hr_payroll_lines ADD COLUMN paid_at TEXT")
    add_col("190b_payroll_line_paid_by", "hr_payroll_lines", "paid_by",
            "ALTER TABLE hr_payroll_lines ADD COLUMN paid_by INTEGER")
    add_col("190c_payroll_line_payment_method", "hr_payroll_lines", "payment_method",
            "ALTER TABLE hr_payroll_lines ADD COLUMN payment_method TEXT")
    add_col("190d_payroll_line_bank_account_id", "hr_payroll_lines", "bank_account_id",
            "ALTER TABLE hr_payroll_lines ADD COLUMN bank_account_id INTEGER")
    add_col("190e_payroll_line_paid_expense_id", "hr_payroll_lines", "paid_expense_id",
            "ALTER TABLE hr_payroll_lines ADD COLUMN paid_expense_id INTEGER")

    # ── 189: turnover not subject to VAT has its own role ───────────────────
    # The default chart keeps it with the rest; chart_lebanon.ensure_current
    # re-points a Lebanese tenant at 7012/7132 at the end of this pass.
    if need("189_exempt_revenue_roles"):
        for _role, _code in (("revenue_exempt", "4000"),
                             ("service_revenue_exempt", "4100")):
            c.execute("INSERT OR IGNORE INTO account_roles (role, code) VALUES (?,?)",
                      (_role, _code))
        done("189_exempt_revenue_roles")

    # ── 188: a reclassification points at the entry it corrects ─────────────
    # An accountant fixes a line posted to the wrong account with a NEW entry
    # (DR right / CR wrong), never by editing the posted line. This column
    # is what ties the two together so the chain is visible from either end.
    add_col("188a_journal_reclassifies", "journal_entries", "reclassifies_id",
            "ALTER TABLE journal_entries ADD COLUMN reclassifies_id INTEGER")

    # ── 187d: stock still wearing a category that was removed in Settings ──
    # Removing a category now clears it off the items (routers/categories.py);
    # this does the same, once, for the ones removed before that was true, so
    # the list and its filter stop showing names the registry no longer has.
    # Marker-guarded: an UPDATE that runs on every boot would undo a category
    # an owner later re-created and re-assigned.
    if need("187d_clear_removed_inventory_categories"):
        c.execute(
            "UPDATE inventory SET category = NULL WHERE category IN "
            "(SELECT name FROM categories WHERE domain = 'inventory' "
            "   AND archived_at IS NOT NULL)")
        c.execute(
            "UPDATE products SET category = NULL WHERE category IN "
            "(SELECT name FROM categories WHERE domain = 'inventory' "
            "   AND archived_at IS NOT NULL)")
        done("187d_clear_removed_inventory_categories")

    # ── 186: a price changed at the till is recorded beside the list price ──
    # `list_price` is what the inventory record said the item sold for, in
    # USD, at the moment of sale. Written on every stock line, so "this line
    # was overridden" is a comparison and not a flag somebody could forget to
    # set. NULL on the rows that predate it and on custom lines, which have
    # no list price to compare against.
    add_col("186a_pos_sale_items_list_price", "pos_sale_items", "list_price",
            "ALTER TABLE pos_sale_items ADD COLUMN list_price REAL")

    # The permission. Unlike 183c this is NOT a copy of anything: nobody
    # could change a stock price at the till before, so nobody gets to on
    # deploy except the owner. Marker-guarded so an owner who later unticks
    # it does not have it re-granted on the next boot.
    if need("186b_pos_price_override_capability"):
        c.execute(
            "INSERT INTO role_permissions "
            "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
            "SELECT id, 'pos_price_override', 1, 0, 0, 0, 0 FROM roles "
            " WHERE name = 'Business Owner' "
            "ON CONFLICT(role_id, module) DO NOTHING")
        done("186b_pos_price_override_capability")

    # Last, after every migration that might have added an account: if this
    # tenant is on a statutory chart, anything not on it is retired. Migrations
    # insert accounts ACTIVE, which on such a tenant means a default-chart code
    # appearing beside the Lebanese one — two charts again, arriving one deploy
    # at a time. Running it here means a future migration cannot reintroduce
    # the problem by forgetting about it.
    # Through the CONNECTION with named rows: the migration cursor returns
    # plain tuples, and handed that, ensure_current failed on its first
    # `row["role"]` --- silently, below --- so no SQLite install on the
    # Lebanese chart ever had a later role (the VAT-exempt revenue accounts,
    # say) pointed at its chart code.
    _rf = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        import chart_lebanon
        chart_lebanon.ensure_current(conn)
        chart_lebanon.reconcile_active(conn)
    except Exception:
        # Never let tidying stop a database coming up --- but say so.
        logging.getLogger("erp.migrations").exception(
            "Chart tidy-up failed; the database starts anyway")
    finally:
        conn.row_factory = _rf

    conn.commit()


# ── Base schema ───────────────────────────────────────────────────────────────

# Connection-string variables we accept, in priority order. Managed hosts do not
# agree on a name: Railway exposes DATABASE_URL plus a private-network variant,
# some templates use POSTGRES_URL. Accepting the common aliases means a working
# deployment doesn't hinge on picking the right one.
_DSN_ENV_NAMES = (
    "DATABASE_URL",
    "DATABASE_PRIVATE_URL",   # Railway internal network (*.railway.internal)
    "POSTGRES_URL",
    "POSTGRESQL_URL",
)


def _pg_dsn():
    """PostgreSQL connection string. A connection-string variable wins (see
    _DSN_ENV_NAMES); otherwise it is assembled from the standard libpq
    variables PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE."""
    for _name in _DSN_ENV_NAMES:
        dsn = (os.environ.get(_name) or "").strip()
        # An unresolved Railway reference arrives literally as "${{...}}" rather
        # than empty - treat that as unset so the error below explains it.
        if dsn and not dsn.startswith("${"):
            return dsn
    # Fail fast instead of silently dialling localhost. On a managed host
    # (Railway / Render / Fly) an empty DATABASE_URL means the service variable
    # was never set, or a ${{Service.VAR}} reference did not resolve because the
    # database service is named differently. Falling through to localhost turns
    # that config mistake into "connection refused to 127.0.0.1:5432", which
    # hides the real cause and looks like a networking fault.
    # PGHOST is still honoured, so the standard libpq variables keep working.
    if not os.environ.get("PGHOST"):
        # Report what actually reached the container. Names only - never values,
        # since these are credentials and this text lands in deploy logs.
        seen = sorted(k for k in os.environ
                      if k.startswith(("PG", "POSTGRES", "DATABASE", "DB_")))
        unresolved = [n for n in _DSN_ENV_NAMES
                      if (os.environ.get(n) or "").startswith("${")]
        detail = (f"Unresolved reference in: {', '.join(unresolved)} - the "
                  f"${{{{Service.VAR}}}} name did not match any service.\n"
                  if unresolved else
                  f"DB-related variables present in the container: "
                  f"{', '.join(seen) if seen else 'NONE'}\n")
        raise RuntimeError(
            "DB_BACKEND=postgres but no PostgreSQL connection string was found.\n"
            f"Looked for: {', '.join(_DSN_ENV_NAMES)}, or PGHOST/PGPORT/PGUSER/"
            "PGPASSWORD/PGDATABASE.\n"
            + detail +
            "Railway does NOT share variables between services automatically -\n"
            "the database service having DATABASE_URL does not give it to the app.\n"
            "On the APPLICATION service's Variables tab, either:\n"
            "  - use Railway's variable picker to insert a reference (it writes\n"
            "    the correct syntax for your service name, hyphens included), or\n"
            "  - paste the literal connection string from the database service,\n"
            "    preferring the internal *.railway.internal host, or\n"
            "  - set PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE as references.\n"
            "Then redeploy - Railway applies variable changes on the next deploy.\n"
            "Set DB_BACKEND=sqlite to run on the file-based database instead."
        )
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "postgres")
    pw   = os.environ.get("PGPASSWORD", "postgres")
    name = os.environ.get("PGDATABASE", "erp")
    return f"postgresql://{user}:{pw}@{host}:{port}/{name}"


def _split_sql_statements(script):
    """Split a SQL script into statements: drop full-line ``--`` comments, then
    split on ``;`` outside single-quoted strings. Sufficient for the generated
    pg_baseline.sql (which never embeds a semicolon inside a string literal)."""
    lines = [ln for ln in script.splitlines() if not ln.lstrip().startswith("--")]
    text = "\n".join(lines)
    stmts, buf, in_str = [], [], False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        buf.append(ch)
        if ch == "'":
            if in_str and i + 1 < n and text[i + 1] == "'":
                buf.append("'"); i += 2; continue
            in_str = not in_str
        elif ch == ";" and not in_str:
            s = "".join(buf).strip().rstrip(";").strip()
            if s:
                stmts.append(s)
            buf = []
        i += 1
    tail = "".join(buf).strip().rstrip(";").strip()
    if tail:
        stmts.append(tail)
    return stmts


def _pg_initialized(raw):
    """True once the baseline has been applied (schema_migrations exists + filled).
    Uses named columns so it works regardless of the connection's row_factory."""
    with raw.cursor() as cur:
        cur.execute("SELECT to_regclass('public.schema_migrations') AS reg")
        row = cur.fetchone()
        reg = row["reg"] if hasattr(row, "keys") else row[0]
        if reg is None:
            return False
        cur.execute("SELECT count(*) AS n FROM schema_migrations")
        row = cur.fetchone()
        return (row["n"] if hasattr(row, "keys") else row[0]) > 0


def _apply_pg_baseline(raw):
    """Apply the squashed Postgres schema (DDL + indexes + migration ledger)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "migrations", "pg_baseline.sql")
    with open(path, encoding="utf-8") as f:
        script = f.read()
    with raw.cursor() as cur:
        for stmt in _split_sql_statements(script):
            cur.execute(stmt)
    raw.commit()


# ── Purchase lines: SQL shared by both backends ──────────────────────────────
# The SQLite chain and the PostgreSQL path have to perform the SAME backfill.
# Writing it twice is how the two schemas drift, and a drift here is invisible
# until a hosted customer opens a purchase order.

_PURCHASE_ITEMS_BACKFILL = """
    INSERT INTO purchase_items
      (purchase_id, inventory_id, product_name, category, quantity, unit_cost,
       discount, discount_pct, tax_rate_id, tax_rate, tax_amount, line_total,
       additional_cost_share, landed_unit_cost, stock_updated)
    SELECT p.id, p.inventory_id, p.product_name, p.category,
           COALESCE(p.quantity, 0), COALESCE(p.unit_cost, 0),
           0, NULL,
           p.tax_rate_id, COALESCE(p.tax_rate, 0), COALESCE(p.tax_amount, 0),
           ROUND(CAST(COALESCE(p.quantity, 0) * COALESCE(p.unit_cost, 0) AS NUMERIC), 2),
           COALESCE(p.additional_costs, 0),
           CASE WHEN COALESCE(p.quantity, 0) > 0
                THEN ROUND(CAST((COALESCE(p.quantity, 0) * COALESCE(p.unit_cost, 0)
                                 + COALESCE(p.additional_costs, 0))
                                / p.quantity AS NUMERIC), 6)
                ELSE NULL END,
           COALESCE(p.stock_updated, 0)
      FROM purchases p
     WHERE NOT EXISTS (SELECT 1 FROM purchase_items x WHERE x.purchase_id = p.id)
"""

_PURCHASE_TOTALS_BACKFILL = """
    UPDATE purchases SET
      subtotal  = COALESCE((SELECT ROUND(CAST(SUM(line_total) AS NUMERIC), 2)
                              FROM purchase_items WHERE purchase_id = purchases.id), 0),
      tax_total = COALESCE((SELECT ROUND(CAST(SUM(tax_amount) AS NUMERIC), 2)
                              FROM purchase_items WHERE purchase_id = purchases.id), 0)
"""

# Every purchase that carried the old single `paid_at` stamp becomes one payment
# for its whole value. `folded_into_purchase = 1` records that this money is
# already inside the purchase's journal entry and must not be posted again.
#
# `NOT EXISTS` rather than a marker check alone: this runs from
# _ensure_pg_post_baseline too, which executes on EVERY boot and every tenant
# provision, and a second pass would otherwise double every historical payment.
_PURCHASE_PAYMENTS_BACKFILL = """
    INSERT INTO purchase_payments
      (purchase_id, amount, paid_currency, method, bank_account_id, note,
       paid_at, created_at, applied_as, folded_into_purchase)
    SELECT p.id,
           ROUND(CAST(COALESCE(p.subtotal, 0) + COALESCE(p.additional_costs, 0)
                      + COALESCE(p.tax_total, 0) AS NUMERIC), 2),
           'USD', p.payment_method, p.bank_account_id,
           'Settled before payments were recorded separately',
           COALESCE(p.paid_at, p.received_at, p.ordered_at),
           COALESCE(p.paid_at, p.received_at, p.ordered_at),
           'folded', 1
      FROM purchases p
     WHERE (p.paid_at IS NOT NULL OR p.status = 'Paid')
       AND COALESCE(p.paid_at, p.received_at, p.ordered_at) IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM purchase_payments x WHERE x.purchase_id = p.id)
"""

# Before this release `received_at` was written only by the move to 'Received'.
# A purchase created already Paid never got one, and seeded history has none at
# all — so rows whose goods demonstrably arrived (their stock was credited)
# carry no record of when.
#
# Settlement now READS that column: an empty one means "not yet delivered", so
# without this every historical purchase would relabel itself 'Prepaid', appear
# in the money-with-suppliers figure, and take its next payment into 1250
# Advances instead of against the payable. The goods are on the shelf; the
# books have to say so.
_PURCHASE_RECEIVED_AT_BACKFILL = """
    UPDATE purchases
       SET received_at = COALESCE(paid_at, ordered_at)
     WHERE received_at IS NULL
       AND COALESCE(paid_at, ordered_at) IS NOT NULL
       AND (COALESCE(stock_updated, 0) = 1 OR status IN ('Received', 'Paid'))
"""

# Anyone already recorded on a service job is field staff. Idempotent by
# construction: it only ever sets the flag on, so a second pass is a no-op —
# and _ensure_pg_post_baseline runs it on every boot.
_FIELD_STAFF_BACKFILL = """
    UPDATE hr_employees SET is_field_staff = 1
     WHERE is_field_staff = 0
       AND EXISTS (SELECT 1 FROM service_job_technicians t
                    WHERE t.employee_id = hr_employees.id)
"""

_PURCHASE_PAID_TOTAL_BACKFILL = """
    UPDATE purchases SET
      paid_total = COALESCE((SELECT ROUND(CAST(SUM(amount) AS NUMERIC), 2)
                               FROM purchase_payments
                              WHERE purchase_id = purchases.id
                                AND voided_at IS NULL), 0)
"""


def _layer_ref_sql(tbl: str, id_expr: str = "pi.id") -> str:
    """Re-point one receipt's cost layers at the LINE that brought the goods in.

    A cost layer used to be keyed by the PO number alone. With several lines on
    one order, two lines of the same item would share a single key, and
    reversing one of them would draw down the other's goods. The line's own id
    is appended so each layer names exactly what created it.

    Deterministic only because the backfill above creates exactly one line per
    existing purchase; it must run in the same migration. `id_expr` differs per
    backend because Postgres will not concatenate an integer onto text.
    """
    return f"""
    UPDATE {tbl} SET source_ref = source_ref || '#' || (
             SELECT {id_expr} FROM purchase_items pi
               JOIN purchases p ON pi.purchase_id = p.id
              WHERE p.po_number = {tbl}.source_ref
                AND pi.inventory_id = {tbl}.inventory_id)
     WHERE source_type = 'purchase'
       AND source_ref IS NOT NULL
       AND source_ref NOT LIKE '%#%'
       AND EXISTS (SELECT 1 FROM purchase_items pi
                     JOIN purchases p ON pi.purchase_id = p.id
                    WHERE p.po_number = {tbl}.source_ref
                      AND pi.inventory_id = {tbl}.inventory_id)
"""


def _ensure_pg_post_baseline(raw):
    """Idempotently create tables added AFTER the squashed baseline snapshot.

    The baseline is applied only once (on a fresh DB), so an already-initialised
    Postgres won't pick up tables introduced in later releases. Running these
    CREATE TABLE IF NOT EXISTS statements on every startup is a no-op once the
    table exists and bridges that gap without a full migration runner."""
    with raw.cursor() as cur:
        # Created first: several statements below write roles into it, and
        # they had drifted above the line that made it. On a database that
        # already had the table nothing failed, so a fresh one was the only
        # place it showed — and fresh databases are exactly what a new
        # deployment is.
        cur.execute(
            "CREATE TABLE IF NOT EXISTS account_roles "
            "(role TEXT PRIMARY KEY, code TEXT NOT NULL, updated_at TEXT)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS hr_attendance (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                employee_id INTEGER NOT NULL,
                date        TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'Present',
                hours       DOUBLE PRECISION,
                note        TEXT,
                created_at  TEXT,
                updated_at  TEXT,
                UNIQUE(employee_id, date)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_attendance_date ON hr_attendance(date)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_hr_attendance_emp  ON hr_attendance(employee_id)")
        # 127_quotation_void / 128_project_void — columns also live in
        # pg_baseline.sql for fresh installs; this bridges DBs initialised
        # before those snapshots.
        cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS void_prev_status TEXT")
        cur.execute("ALTER TABLE projects ADD COLUMN IF NOT EXISTS void_prev_status TEXT")
        # 129_invoice_approval_status — the approval gate for invoices (which have
        # no stored status column of their own).
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS approval_status TEXT")
        # 130_branch_dimension — branch == warehouse. Add the location link to
        # operational tables that lacked it, then backfill existing rows to the
        # default warehouse so single-branch installs are unaffected.
        cur.execute("ALTER TABLE warehouses ADD COLUMN IF NOT EXISTS phone TEXT")
        for _tbl in ("expenses", "invoices", "quotations", "cash_drawers", "hr_employees"):
            cur.execute(
                f"ALTER TABLE {_tbl} ADD COLUMN IF NOT EXISTS branch_id "
                f"INTEGER REFERENCES warehouses(id)"
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_branch ON {_tbl}(branch_id)"
            )
            cur.execute(
                f"UPDATE {_tbl} SET branch_id="
                f"(SELECT id FROM warehouses WHERE is_default=1 LIMIT 1) "
                f"WHERE branch_id IS NULL"
            )
        # 131_branch_hierarchy — per-user home branch + GL branch tag.
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS branch_id "
                    "INTEGER REFERENCES warehouses(id)")
        cur.execute("ALTER TABLE journal_entries ADD COLUMN IF NOT EXISTS branch_id "
                    "INTEGER REFERENCES warehouses(id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_branch ON users(branch_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_journal_entries_branch "
                    "ON journal_entries(branch_id)")
        cur.execute("UPDATE users SET branch_id="
                    "(SELECT id FROM warehouses WHERE is_default=1 LIMIT 1) "
                    "WHERE branch_id IS NULL")
        cur.execute("UPDATE journal_entries SET branch_id="
                    "(SELECT id FROM warehouses WHERE is_default=1 LIMIT 1) "
                    "WHERE branch_id IS NULL")
        # 132_recruitment_branch — branch-scope recruitment.
        for _tbl in ("recruitment_positions", "recruitment_applicants"):
            cur.execute(
                f"ALTER TABLE {_tbl} ADD COLUMN IF NOT EXISTS branch_id "
                f"INTEGER REFERENCES warehouses(id)"
            )
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_branch ON {_tbl}(branch_id)")
            cur.execute(
                f"UPDATE {_tbl} SET branch_id="
                f"(SELECT id FROM warehouses WHERE is_default=1 LIMIT 1) "
                f"WHERE branch_id IS NULL"
            )
        # 133_item_currency — native currency for sale price (floats) + supplier
        # cost entry (locked to USD at receive). Defaults keep existing rows USD.
        cur.execute("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS price_currency TEXT DEFAULT 'USD'")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS cost_currency TEXT DEFAULT 'USD'")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS cost_exchange_rate DOUBLE PRECISION")
        # 134_product_variants — parent product layer + flexible attributes.
        # inventory stays the SKU; product_id NULL = standalone simple item.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id           INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                name         TEXT NOT NULL,
                category     TEXT,
                brand        TEXT,
                description  TEXT,
                product_kind TEXT NOT NULL DEFAULT 'variant',
                barcode      TEXT,
                created_at   TEXT,
                archived_at  TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_products_category ON products(category)")
        cur.execute("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS product_id INTEGER REFERENCES products(id)")
        cur.execute("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS variant_label TEXT")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_inventory_product ON inventory(product_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS attribute_defs (
                id              INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                scope_type      TEXT NOT NULL DEFAULT 'global',
                scope_value     TEXT,
                name            TEXT NOT NULL,
                input_type      TEXT NOT NULL DEFAULT 'enum',
                options         TEXT,
                is_variant_axis INTEGER NOT NULL DEFAULT 1,
                sort_order      INTEGER NOT NULL DEFAULT 0,
                created_at      TEXT,
                UNIQUE(scope_type, scope_value, name)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS item_attributes (
                id           INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                inventory_id INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
                name         TEXT NOT NULL,
                value        TEXT,
                UNIQUE(inventory_id, name)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_item_attributes_inv ON item_attributes(inventory_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_item_attributes_nv ON item_attributes(name, value)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS product_attributes (
                id         INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                name       TEXT NOT NULL,
                value      TEXT,
                UNIQUE(product_id, name)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_product_attributes_pid ON product_attributes(product_id)")
        # 135_promotions — automatic POS discounts (time/quantity bound).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS promotions (
                id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                name           TEXT NOT NULL,
                scope_type     TEXT NOT NULL DEFAULT 'all',
                scope_value    TEXT,
                discount_type  TEXT NOT NULL DEFAULT 'percent',
                discount_value DOUBLE PRECISION NOT NULL DEFAULT 0,
                start_date     TEXT,
                end_date       TEXT,
                max_quantity   INTEGER,
                used_quantity  INTEGER NOT NULL DEFAULT 0,
                active         INTEGER NOT NULL DEFAULT 1,
                created_at     TEXT,
                archived_at    TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_promotions_active ON promotions(active, scope_type)")
        cur.execute("ALTER TABLE pos_sale_items ADD COLUMN IF NOT EXISTS promotion_id INTEGER REFERENCES promotions(id)")
        # 136_categories — owner-defined category registry (per domain).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                domain      TEXT NOT NULL,
                name        TEXT NOT NULL,
                sort_order  INTEGER NOT NULL DEFAULT 0,
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT,
                archived_at TEXT,
                UNIQUE(domain, name)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_categories_domain ON categories(domain, active)")
        cur.execute("ALTER TABLE categories ADD COLUMN IF NOT EXISTS account_code TEXT")
        # 137 — notification message i18n (re-render title/body per viewer language).
        cur.execute("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS msg_key TEXT")
        cur.execute("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS params TEXT")
        # 138 — tamper-evident audit-log hash chain.
        cur.execute("ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS prev_hash TEXT")
        cur.execute("ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS row_hash TEXT")
        # 139 — client communications. Mirrors the SQLite migration; see there
        # for why only the token HASH is stored and why tokens are per-tenant.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS document_shares (
                id           INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                entity_type  TEXT NOT NULL,
                entity_id    INTEGER NOT NULL,
                token_hash   TEXT NOT NULL UNIQUE,
                expires_at   TEXT,
                revoked_at   TEXT,
                view_count   INTEGER NOT NULL DEFAULT 0,
                last_seen_at TEXT,
                created_by   INTEGER,
                created_at   TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_doc_shares_entity "
                    "ON document_shares(entity_type, entity_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS communications_log (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                channel     TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id   INTEGER NOT NULL,
                recipient   TEXT,
                subject     TEXT,
                status      TEXT NOT NULL,
                error       TEXT,
                share_id    INTEGER REFERENCES document_shares(id),
                sent_by     INTEGER,
                sent_at     TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_comms_entity "
                    "ON communications_log(entity_type, entity_id, sent_at)")

        # 140/141 — document line columns.
        #
        # These MUST be here as well as in the SQLite migration chain. The two
        # backends have completely separate migration mechanisms: SQLite replays
        # _run_migrations, PostgreSQL applies a squashed baseline plus this
        # function. Adding a column to only one of them leaves the other missing
        # it, and the failure surfaces as a 500 on the first INSERT — which is
        # exactly what happened: invoice creation broke in production while
        # every SQLite test passed.
        for tbl in ("invoice_items", "quotation_items"):
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS inventory_id INTEGER")
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS promotion_id INTEGER")
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS discount_pct DOUBLE PRECISION")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_invoice_items_inventory "
                    "ON invoice_items(inventory_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quotation_items_inventory "
                    "ON quotation_items(inventory_id)")
        # 142 — the company logo, stored per tenant instead of as one shared
        # file. BYTEA is the Postgres spelling of the chain's BLOB.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS company_logo (
                id         INTEGER PRIMARY KEY CHECK (id = 1),
                data       BYTEA NOT NULL,
                mime       TEXT NOT NULL,
                filename   TEXT,
                size_bytes INTEGER,
                updated_at TEXT
            )
        """)
        # 143 — receipt vouchers. UNIQUE(invoice_id) is what makes a voucher one
        # reprintable document rather than a new one per printing; see the chain
        # migration for why that distinction matters to the customer holding it.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS receipt_vouchers (
                id         INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id) ON DELETE CASCADE,
                number     TEXT NOT NULL,
                created_by INTEGER,
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_receipt_vouchers_invoice "
                    "ON receipt_vouchers(invoice_id)")
        # 144 — service module. Customer equipment, the jobs done on it, and the
        # lines those jobs carry. Mirrors migrations 144a-f in the SQLite chain;
        # this branch is what reaches Postgres tenants provisioned before this
        # release, which is the failure the three-places rule exists to prevent.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS service_equipment (
                id            INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                client_id     INTEGER NOT NULL REFERENCES clients(id),
                name          TEXT NOT NULL,
                manufacturer  TEXT,
                model         TEXT,
                serial_number TEXT,
                install_date  TEXT,
                location      TEXT,
                inventory_id  INTEGER REFERENCES inventory(id),
                notes         TEXT,
                branch_id     INTEGER REFERENCES warehouses(id),
                created_at    TEXT NOT NULL,
                archived_at   TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_service_equipment_client "
                    "ON service_equipment(client_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_service_equipment_serial "
                    "ON service_equipment(serial_number)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_service_equipment_branch "
                    "ON service_equipment(branch_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS service_jobs (
                id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                job_number     TEXT NOT NULL UNIQUE,
                client_id      INTEGER NOT NULL REFERENCES clients(id),
                equipment_id   INTEGER REFERENCES service_equipment(id),
                job_type       TEXT NOT NULL DEFAULT 'Repair',
                status         TEXT NOT NULL DEFAULT 'Draft',
                priority       TEXT NOT NULL DEFAULT 'Normal',
                scheduled_date TEXT,
                completed_at   TEXT,
                assigned_to    INTEGER REFERENCES users(id),
                reported_fault TEXT,
                work_done      TEXT,
                warehouse_id   INTEGER REFERENCES warehouses(id),
                branch_id      INTEGER REFERENCES warehouses(id),
                parts_cost     DOUBLE PRECISION NOT NULL DEFAULT 0,
                subtotal       DOUBLE PRECISION NOT NULL DEFAULT 0,
                tax_total      DOUBLE PRECISION NOT NULL DEFAULT 0,
                total          DOUBLE PRECISION NOT NULL DEFAULT 0,
                cancel_reason  TEXT,
                created_by     INTEGER,
                created_at     TEXT NOT NULL,
                updated_at     TEXT,
                archived_at    TEXT
            )
        """)
        for _col in ("status", "client_id", "equipment_id", "scheduled_date", "branch_id"):
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_service_jobs_{_col} "
                        f"ON service_jobs({_col})")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS service_job_lines (
                id           INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                job_id       INTEGER NOT NULL REFERENCES service_jobs(id) ON DELETE CASCADE,
                line_type    TEXT NOT NULL DEFAULT 'charge',
                inventory_id INTEGER REFERENCES inventory(id),
                name         TEXT NOT NULL,
                quantity     DOUBLE PRECISION NOT NULL DEFAULT 1,
                unit_price   DOUBLE PRECISION NOT NULL DEFAULT 0,
                discount     DOUBLE PRECISION NOT NULL DEFAULT 0,
                discount_pct DOUBLE PRECISION,
                tax_rate_id  INTEGER REFERENCES tax_rates(id),
                tax_rate     DOUBLE PRECISION,
                tax_amount   DOUBLE PRECISION,
                unit_cost    DOUBLE PRECISION,
                cost_total   DOUBLE PRECISION,
                consumed_at  TEXT,
                line_no      INTEGER NOT NULL DEFAULT 0
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_service_job_lines_job "
                    "ON service_job_lines(job_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_service_job_lines_item "
                    "ON service_job_lines(inventory_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS invoice_installments (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
                seq         INTEGER NOT NULL,
                due_date    TEXT NOT NULL,
                amount      DOUBLE PRECISION NOT NULL,
                note        TEXT,
                created_at  TEXT NOT NULL
            )
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_installments_invoice_seq "
                    "ON invoice_installments(invoice_id, seq)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_installments_due "
                    "ON invoice_installments(due_date)")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS service_job_id "
                    "INTEGER REFERENCES service_jobs(id)")
        # Partial unique index: one LIVE invoice per job, enforced by the
        # database so a double-click cannot bill the same work twice. The
        # voided_at predicate is what lets a voided invoice free the job to be
        # billed again; without it the void strands the work forever.
        cur.execute("DROP INDEX IF EXISTS idx_invoices_service_job")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_service_job "
                    "ON invoices(service_job_id) "
                    "WHERE service_job_id IS NOT NULL AND voided_at IS NULL")
        cur.execute("ALTER TABLE invoice_items ADD COLUMN IF NOT EXISTS revenue_account TEXT")
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS "
                    "recurring_occurrence_id INTEGER")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "pay_type TEXT DEFAULT 'Salaried'")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "hourly_rate DOUBLE PRECISION DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "hours_worked DOUBLE PRECISION DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "hourly_rate DOUBLE PRECISION DEFAULT 0")
        cur.execute("ALTER TABLE exchange_rates ADD COLUMN IF NOT EXISTS "
                    "currency TEXT NOT NULL DEFAULT 'LBP'")
        cur.execute("ALTER TABLE exchange_rates ADD COLUMN IF NOT EXISTS "
                    "effective_date TEXT")
        cur.execute("""CREATE TABLE IF NOT EXISTS bank_accounts (
            id SERIAL PRIMARY KEY, name TEXT NOT NULL, bank_name TEXT,
            account_number TEXT, iban TEXT, swift TEXT,
            currency TEXT NOT NULL DEFAULT 'USD', account_code TEXT,
            opening_balance DOUBLE PRECISION NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1, notes TEXT,
            branch_id INTEGER, archived_at TEXT, created_at TEXT NOT NULL)""")
        cur.execute("ALTER TABLE invoice_payments ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        # 167: an asset's cost account, and where a gain or loss on selling
        # one goes. Placed after the role table exists, as 160 is.
        for _c, _n, _t, _s, _b in (
                ("4920", "Gain on Asset Disposal", "Income", "Other Income", "credit"),
                ("6930", "Loss on Asset Disposal", "Expense", "Other Expense", "debit")):
            cur.execute(
                "INSERT INTO chart_of_accounts "
                "(code, name, type, subtype, normal_balance, is_system, "
                " is_active, created_at) VALUES (%s,%s,%s,%s,%s,1,1,now()::text) "
                "ON CONFLICT (code) DO NOTHING", (_c, _n, _t, _s, _b))
        for _r, _c in (("fixed_asset", "1500"), ("gain_on_disposal", "4920"),
                       ("loss_on_disposal", "6930")):
            cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                        "VALUES (%s,%s,now()::text) "
                        "ON CONFLICT (role) DO NOTHING", (_r, _c))
        for _col, _type in (
                ("is_opening_balance", "INTEGER NOT NULL DEFAULT 0"),
                ("payment_method", "TEXT"),
                ("bank_account_id", "INTEGER"),
                ("acquisition_entry_id", "INTEGER"),
                ("disposal_method", "TEXT"),
                ("disposal_bank_account_id", "INTEGER"),
                ("disposal_vat", "DOUBLE PRECISION"),
                ("disposal_gain_loss", "DOUBLE PRECISION"),
                ("disposal_entry_id", "INTEGER")):
            cur.execute("ALTER TABLE fixed_assets ADD COLUMN IF NOT EXISTS "
                        + _col + " " + _type)
        # 170_sale_commitments — what a customer has paid for and not yet
        # received. Created after every other table above: it points at
        # invoices, invoice_items, inventory, clients and warehouses, and a
        # fresh database builds this file top to bottom.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sale_commitments (
                id                 INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                invoice_id         INTEGER NOT NULL,
                invoice_item_id    INTEGER,
                inventory_id       INTEGER NOT NULL,
                client_id          INTEGER NOT NULL,
                quantity_ordered   DOUBLE PRECISION NOT NULL,
                quantity_allocated DOUBLE PRECISION NOT NULL DEFAULT 0,
                quantity_fulfilled DOUBLE PRECISION NOT NULL DEFAULT 0,
                unit_price         DOUBLE PRECISION NOT NULL DEFAULT 0,
                unit_tax           DOUBLE PRECISION NOT NULL DEFAULT 0,
                status             TEXT    NOT NULL DEFAULT 'awaiting',
                warehouse_id       INTEGER,
                promised_date      TEXT,
                approved_by        INTEGER,
                created_at         TEXT    NOT NULL,
                created_by         INTEGER,
                closed_at          TEXT,
                closed_by          INTEGER
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_commitments_item "
                    "ON sale_commitments(inventory_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_commitments_client "
                    "ON sale_commitments(client_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_commitments_invoice "
                    "ON sale_commitments(invoice_id)")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS commitment_deliveries (
                id            INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                commitment_id INTEGER NOT NULL,
                quantity      DOUBLE PRECISION NOT NULL,
                unit_cost     DOUBLE PRECISION NOT NULL DEFAULT 0,
                warehouse_id  INTEGER,
                note          TEXT,
                created_at    TEXT    NOT NULL,
                created_by    INTEGER
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_commitment "
                    "ON commitment_deliveries(commitment_id)")

        # 169_free_deleted_usernames — a soft-deleted user went on holding a
        # UNIQUE username, so the same person could never be recreated. The
        # delete path suffixes new ones; this reaches rows that predate it, and
        # skips a row already carrying its own suffix so it is a no-op after
        # the first pass.
        cur.execute("UPDATE users SET username = username || '#deleted' || id "
                    " WHERE deleted_at IS NOT NULL "
                    "   AND username NOT LIKE ('%#deleted' || id::text)")
        # 168_service_two_states — Draft / Scheduled / In Progress were three
        # names for "not done yet", and Completed is now Done. Idempotent, so
        # running it on every start is a no-op once the rows have moved.
        cur.execute("UPDATE service_jobs SET status='Open' "
                    " WHERE status IN ('Draft','Scheduled','In Progress')")
        cur.execute("UPDATE service_jobs SET status='Done' "
                    " WHERE status='Completed'")
        # 167j: assets that predate acquisition posting are opening balances.
        # MARKER-GUARDED, and the guard is load-bearing rather than tidiness.
        #
        # This ran unguarded, on every worker boot, for every tenant schema --
        # while its SQLite twin has always been behind need("167j_..."). An
        # asset is inserted with acquisition_entry_id NULL and only gets one
        # when it is approved; if a capex policy holds it, any deploy in that
        # window relabelled it an opening balance. approval_engine then posts
        # the acquisition only `if not acquisition_entry_id and not
        # is_opening_balance`, so it skipped -- and the asset went on the
        # register but never into the general ledger. No error, no log line,
        # and a balance sheet quietly short by its cost.
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='167j_existing_assets_are_openings'")
        if not cur.fetchone():
            cur.execute("UPDATE fixed_assets SET is_opening_balance = 1 "
                        " WHERE acquisition_entry_id IS NULL")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('167j_existing_assets_are_openings', "
                        "        now()::text)")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS source_type TEXT")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS source_reference TEXT")
        cur.execute("ALTER TABLE recurring_expenses ADD COLUMN IF NOT EXISTS "
                    "spread_across_period INTEGER NOT NULL DEFAULT 0")
        # 158: customer stock reservations. The aggregate stays on
        # inventory.reserved_quantity; this says whose each hold is.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS stock_reservations (
                id            INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                inventory_id  INTEGER NOT NULL REFERENCES inventory(id),
                client_id     INTEGER REFERENCES clients(id),
                quantity      DOUBLE PRECISION NOT NULL,
                status        TEXT    NOT NULL DEFAULT 'held',
                note          TEXT,
                warehouse_id  INTEGER REFERENCES warehouses(id),
                created_at    TEXT    NOT NULL,
                created_by    INTEGER REFERENCES users(id),
                closed_at     TEXT,
                closed_by     INTEGER REFERENCES users(id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_reservations_item "
                    "ON stock_reservations(inventory_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_reservations_client "
                    "ON stock_reservations(client_id, status)")
        # 159: one payment across however many invoices it settled, so a
        # receipt can be written for what the customer actually did.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS customer_payments (
                id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                client_id      INTEGER NOT NULL REFERENCES clients(id),
                amount         DOUBLE PRECISION NOT NULL,
                currency       TEXT    NOT NULL DEFAULT 'USD',
                paid_amount    DOUBLE PRECISION,
                exchange_rate  DOUBLE PRECISION,
                method         TEXT,
                note           TEXT,
                voucher_number TEXT,
                created_at     TEXT    NOT NULL,
                created_by     INTEGER REFERENCES users(id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_customer_payments_client "
                    "ON customer_payments(client_id)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_customer_payments_voucher "
                    "ON customer_payments(voucher_number) "
                    "WHERE voucher_number IS NOT NULL")
        cur.execute("ALTER TABLE invoice_payments ADD COLUMN IF NOT EXISTS "
                    "customer_payment_id INTEGER")
        # 161: the currency a sales document was agreed in, beside the base
        # figures rather than instead of them.
        for _t, _cs in (
            ("invoices", ("txn_amount", "txn_subtotal", "txn_tax_total")),
            ("quotations", ("txn_total", "txn_tax_total")),
            ("service_jobs", ("txn_total", "txn_subtotal", "txn_tax_total")),
        ):
            cur.execute(f"ALTER TABLE {_t} ADD COLUMN IF NOT EXISTS currency TEXT")
            cur.execute(f"ALTER TABLE {_t} ADD COLUMN IF NOT EXISTS "
                        f"exchange_rate DOUBLE PRECISION")
            for _c in _cs:
                cur.execute(f"ALTER TABLE {_t} ADD COLUMN IF NOT EXISTS "
                            f"{_c} DOUBLE PRECISION")
        for _t in ("invoice_items", "quotation_items"):
            cur.execute(f"ALTER TABLE {_t} ADD COLUMN IF NOT EXISTS "
                        f"txn_unit_price DOUBLE PRECISION")
            cur.execute(f"ALTER TABLE {_t} ADD COLUMN IF NOT EXISTS "
                        f"txn_tax_amount DOUBLE PRECISION")
        # 162: the obligation a payment settled, in the invoice's currency,
        # and the realised exchange difference against what was handed over.
        cur.execute("ALTER TABLE invoice_payments ADD COLUMN IF NOT EXISTS "
                    "txn_amount DOUBLE PRECISION")
        cur.execute("ALTER TABLE invoice_payments ADD COLUMN IF NOT EXISTS "
                    "fx_difference DOUBLE PRECISION")
        # 164: a payment plan against the account rather than the invoices.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS client_payment_plans (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                client_id   INTEGER NOT NULL REFERENCES clients(id),
                total       DOUBLE PRECISION NOT NULL,
                frequency   TEXT    NOT NULL DEFAULT 'monthly',
                status      TEXT    NOT NULL DEFAULT 'active',
                note        TEXT,
                created_at  TEXT    NOT NULL,
                created_by  INTEGER REFERENCES users(id),
                closed_at   TEXT,
                closed_by   INTEGER REFERENCES users(id)
            )
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_client_plan_active "
                    "ON client_payment_plans(client_id) WHERE status = 'active'")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS client_plan_installments (
                id        INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                plan_id   INTEGER NOT NULL REFERENCES client_payment_plans(id)
                          ON DELETE CASCADE,
                seq       INTEGER NOT NULL,
                due_date  TEXT    NOT NULL,
                amount    DOUBLE PRECISION NOT NULL
            )
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_client_plan_seq "
                    "ON client_plan_installments(plan_id, seq)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_client_plan_due "
                    "ON client_plan_installments(due_date)")
        cur.execute("ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS "
                    "plan_id INTEGER")
        # 165 and 166 live HERE, after every CREATE in this function, not up
        # beside the bank-accounts table where they were first written. An
        # existing tenant already had pos_sales and customer_payments so the
        # ordering never showed; a brand-new Postgres database does not, and
        # init failed on the first ALTER.
        # 165: the three that could not name an account.
        cur.execute("ALTER TABLE pos_sales ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        cur.execute("ALTER TABLE recurring_expenses ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        cur.execute("ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        # 171: a purchase can be taken back, the way an invoice can.
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "voided_at TEXT")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "void_reason TEXT")
        # 166: how a supplier and a payroll were paid.
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "payment_method TEXT")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        cur.execute("ALTER TABLE hr_payroll_runs ADD COLUMN IF NOT EXISTS "
                    "payment_method TEXT")
        cur.execute("ALTER TABLE hr_payroll_runs ADD COLUMN IF NOT EXISTS "
                    "bank_account_id INTEGER")
        # 163: currency differences an accountant can work with.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS fx_revaluation_runs (
                id               INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                currency         TEXT    NOT NULL,
                account_code     TEXT,
                counted_amount   DOUBLE PRECISION NOT NULL,
                exchange_rate    DOUBLE PRECISION NOT NULL,
                book_base        DOUBLE PRECISION NOT NULL,
                counted_base     DOUBLE PRECISION NOT NULL,
                difference       DOUBLE PRECISION NOT NULL,
                journal_entry_id INTEGER REFERENCES journal_entries(id),
                as_of            TEXT    NOT NULL,
                note             TEXT,
                created_at       TEXT    NOT NULL,
                created_by       INTEGER REFERENCES users(id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_fx_runs_asof "
                    "ON fx_revaluation_runs(as_of)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS fx_reconciliations (
                id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                kind           TEXT NOT NULL,
                ref_id         INTEGER NOT NULL,
                status         TEXT NOT NULL DEFAULT 'reconciled',
                note           TEXT,
                reconciled_at  TEXT NOT NULL,
                reconciled_by  INTEGER REFERENCES users(id)
            )
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_fx_recon_ref "
                    "ON fx_reconciliations(kind, ref_id)")
        cur.execute("UPDATE invoices SET source_type='pos' WHERE source_type IS NULL "
                    "AND id IN (SELECT invoice_id FROM pos_sales)")
        cur.execute("UPDATE invoices SET source_type='service', source_reference = "
                    "(SELECT j.job_number FROM service_jobs j WHERE j.id = invoices.service_job_id) "
                    "WHERE source_type IS NULL AND service_job_id IS NOT NULL")
        cur.execute("UPDATE invoices SET source_type='quotation', source_reference = "
                    "(SELECT q.quote_number FROM quotations q WHERE q.id = invoices.quotation_id) "
                    "WHERE source_type IS NULL AND quotation_id IS NOT NULL")
        cur.execute("UPDATE invoices SET source_type='project' "
                    "WHERE source_type IS NULL AND project_id IS NOT NULL")
        cur.execute("UPDATE invoices SET source_type='sales' WHERE source_type IS NULL")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_invoices_source ON invoices(source_type)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pos_sales_created ON pos_sales(created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_invoices_created ON invoices(created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_invoices_due_date ON invoices(due_date)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(date)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_invoice_payments_paid_at ON invoice_payments(paid_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_stock_movements_created ON stock_movements(created_at)")
        for _sql in (
            "ALTER TABLE clients ADD COLUMN IF NOT EXISTS financial_id TEXT",
            "ALTER TABLE clients ADD COLUMN IF NOT EXISTS preferred_currency TEXT",
            "ALTER TABLE clients ADD COLUMN IF NOT EXISTS vat_status TEXT NOT NULL DEFAULT 'subject'",
            "ALTER TABLE clients ADD COLUMN IF NOT EXISTS allow_installments INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE clients ADD COLUMN IF NOT EXISTS default_installment_count INTEGER",
            "ALTER TABLE clients ADD COLUMN IF NOT EXISTS default_installment_frequency TEXT",
        ):
            cur.execute(_sql)
        # 159b: existing customers keep the permission they already had — see
        # the SQLite chain for why. Guarded by the marker so it runs once: a
        # re-run would re-enable a customer an admin had deliberately stopped.
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='159b_installments_backfill'")
        if not cur.fetchone():
            cur.execute("UPDATE clients SET allow_installments = 1 "
                        "WHERE COALESCE(allow_installments, 0) = 0")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('159b_installments_backfill', now()::text)")
        cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                    "VALUES ('bank', '1000', to_char(now(),'YYYY-MM-DD HH24:MI:SS')) "
                    "ON CONFLICT (role) DO NOTHING")
        cur.execute("UPDATE exchange_rates SET effective_date = substr(created_at, 1, 10) "
                    "WHERE effective_date IS NULL AND created_at IS NOT NULL")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_exchange_rates_lookup "
                    "ON exchange_rates(currency, effective_date)")
        cur.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS name_ar TEXT")
        cur.execute("ALTER TABLE chart_of_accounts ADD COLUMN IF NOT EXISTS "
                    "is_postable INTEGER NOT NULL DEFAULT 1")
        for _role, _code in _DEFAULT_ACCOUNT_ROLES:
            cur.execute(
                "INSERT INTO account_roles (role, code, updated_at) "
                "VALUES (%s, %s, to_char(now(),'YYYY-MM-DD HH24:MI:SS')) "
                "ON CONFLICT (role) DO NOTHING", (_role, _code))

        # 160: euro cash gets its own account, so a euro balance can be
        # revalued without unpicking it from the dollars. Placed AFTER the
        # role table is created: the loop above seeds it on a fresh database,
        # and this reaches a tenant whose role migration has already run.
        cur.execute(
            "INSERT INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('1020','Cash — EUR','Asset','Current Asset','debit',1,1,now()::text) "
            "ON CONFLICT (code) DO NOTHING")
        cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                    "VALUES ('cash_eur','1020',now()::text) "
                    "ON CONFLICT (role) DO NOTHING")
        cur.execute(
            "INSERT INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('4100','Service Revenue','Income','Operating Income','credit',1,1,"
            "to_char(now(),'YYYY-MM-DD HH24:MI:SS')) ON CONFLICT (code) DO NOTHING"
        )
        cur.execute(
            "INSERT INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('2400','Deferred Revenue','Liability','Current Liability','credit',1,1,"
            "to_char(now(),'YYYY-MM-DD HH24:MI:SS')) ON CONFLICT (code) DO NOTHING"
        )
        cur.execute(
            "INSERT INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('1300','Prepaid Expenses','Asset','Current Asset','debit',1,1,"
            "to_char(now(),'YYYY-MM-DD HH24:MI:SS')) ON CONFLICT (code) DO NOTHING"
        )
        # 172: a purchase is a document with LINES.
        cur.execute("""CREATE TABLE IF NOT EXISTS purchase_items (
            id                    INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            purchase_id           INTEGER NOT NULL,
            inventory_id          INTEGER,
            product_name          TEXT NOT NULL,
            category              TEXT,
            quantity              DOUBLE PRECISION NOT NULL DEFAULT 1,
            unit_cost             DOUBLE PRECISION NOT NULL DEFAULT 0,
            discount              DOUBLE PRECISION NOT NULL DEFAULT 0,
            discount_pct          DOUBLE PRECISION,
            tax_rate_id           INTEGER,
            tax_rate              DOUBLE PRECISION NOT NULL DEFAULT 0,
            tax_amount            DOUBLE PRECISION NOT NULL DEFAULT 0,
            line_total            DOUBLE PRECISION NOT NULL DEFAULT 0,
            additional_cost_share DOUBLE PRECISION NOT NULL DEFAULT 0,
            landed_unit_cost      DOUBLE PRECISION,
            stock_updated         INTEGER NOT NULL DEFAULT 0)""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_purchase_items_purchase "
                    "ON purchase_items(purchase_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_purchase_items_inventory "
                    "ON purchase_items(inventory_id)")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "subtotal DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "tax_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        # The backfills are guarded by their own markers. This function runs on
        # EVERY boot and every tenant provision, so an unguarded INSERT would
        # duplicate every line each time the app restarted — doubling stock
        # value and spend, quietly, across every hosted tenant. NOT EXISTS
        # inside the statement is the second belt.
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='172c_purchase_items_backfill'")
        if not cur.fetchone():
            cur.execute(_PURCHASE_ITEMS_BACKFILL)
            cur.execute(_PURCHASE_TOTALS_BACKFILL)
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('172c_purchase_items_backfill', now()::text)")
        # 172e: the eight per-item columns, now that every reader is off them.
        for _col in ("inventory_id", "product_name", "category", "quantity",
                     "unit_cost", "tax_rate_id", "tax_rate", "tax_amount"):
            cur.execute(f"ALTER TABLE purchases DROP COLUMN IF EXISTS {_col}")
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='172d_purchase_layer_refs'")
        if not cur.fetchone():
            for _tbl in ("inventory_lots", "inventory_cost_layers"):
                cur.execute(_layer_ref_sql(_tbl, "pi.id::text"))
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('172d_purchase_layer_refs', now()::text)")
        # 173: a corrected till sale points back at the one it replaced.
        cur.execute("ALTER TABLE pos_sales ADD COLUMN IF NOT EXISTS "
                    "amended_from INTEGER")
        # 174: paying for a purchase is its own event, so a pre-ordered
        # delivery can be paid for before the goods arrive.
        cur.execute("""CREATE TABLE IF NOT EXISTS purchase_payments (
            id              INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            purchase_id     INTEGER NOT NULL,
            amount          DOUBLE PRECISION NOT NULL,
            paid_currency   TEXT NOT NULL DEFAULT 'USD',
            paid_amount     DOUBLE PRECISION,
            exchange_rate   DOUBLE PRECISION,
            method          TEXT DEFAULT 'Cash',
            bank_account_id INTEGER,
            note            TEXT,
            paid_at         TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            created_by      INTEGER,
            voided_at       TEXT,
            void_reason     TEXT,
            applied_as      TEXT NOT NULL DEFAULT 'advance',
            folded_into_purchase INTEGER NOT NULL DEFAULT 0)""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_purchase_payments_purchase "
                    "ON purchase_payments(purchase_id)")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "paid_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute(
            "INSERT INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('1250','Advances to Suppliers','Asset','Current Asset','debit',1,1,"
            "to_char(now(),'YYYY-MM-DD HH24:MI:SS')) ON CONFLICT (code) DO NOTHING")
        cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                    "VALUES ('supplier_advance','1250',now()::text) "
                    "ON CONFLICT (role) DO NOTHING")
        # Marker-guarded, same as 172c and for the same reason: this function
        # runs on every boot, and an unguarded pass would invent a second
        # payment for every historical purchase — doubling what the books say
        # each supplier has been given.
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='174c_purchase_payments_backfill'")
        if not cur.fetchone():
            cur.execute(_PURCHASE_RECEIVED_AT_BACKFILL)
            cur.execute(_PURCHASE_PAYMENTS_BACKFILL)
            cur.execute(_PURCHASE_PAID_TOTAL_BACKFILL)
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('174c_purchase_payments_backfill', now()::text)")
        # 175: a service job is attended by people, not by a login. Several of
        # them, from hr_employees. No backfill — see the SQLite chain for why
        # service_jobs.assigned_to is kept rather than dropped.
        cur.execute("""CREATE TABLE IF NOT EXISTS service_job_technicians (
            id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            job_id      INTEGER NOT NULL,
            employee_id INTEGER NOT NULL,
            created_at  TEXT NOT NULL,
            UNIQUE (job_id, employee_id))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sjt_job "
                    "ON service_job_technicians(job_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sjt_employee "
                    "ON service_job_technicians(employee_id)")
        # 176: who goes out on service calls. The backfill only ever turns the
        # flag ON, so it is safe to re-run — which this function does on every
        # boot — but it is marker-guarded as well, like every other backfill.
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "is_field_staff INTEGER NOT NULL DEFAULT 0")
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='176a_field_staff_backfill'")
        if not cur.fetchone():
            cur.execute(_FIELD_STAFF_BACKFILL)
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('176a_field_staff_backfill', now()::text)")
        # 177-179: the fingerprint clock. A ZKTeco terminal on the
        # customer's LAN cannot be reached from here, so an agent at the site
        # pushes punches to us; time_devices holds that agent's credential.
        # Only the token HASH is stored — the serial number is printed on the
        # box and identifies a device without authenticating one.
        cur.execute("""CREATE TABLE IF NOT EXISTS time_devices (
            id            INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            name          TEXT NOT NULL,
            serial_number TEXT,
            branch_id     INTEGER,
            token_hash    TEXT NOT NULL UNIQUE,
            token_prefix  TEXT,
            last_seen_at  TEXT,
            last_punch_at TEXT,
            agent_version TEXT,
            window_started_at TEXT,
            window_count  INTEGER NOT NULL DEFAULT 0,
            revoked_at    TEXT,
            created_by    INTEGER,
            created_at    TEXT NOT NULL,
            updated_at    TEXT)""")
        # The UNIQUE is what makes a re-sent batch harmless: the agent replays
        # an overlapping window after any crash, so ingest absorbs the repeat
        # instead of rejecting it. employee_id is nullable because a finger is
        # enrolled on the terminal before anyone here says whose it is.
        cur.execute("""CREATE TABLE IF NOT EXISTS time_punches (
            id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            device_id      INTEGER NOT NULL,
            device_user_id TEXT NOT NULL,
            employee_id    INTEGER,
            punched_at     TEXT NOT NULL,
            local_date     TEXT NOT NULL,
            direction      TEXT,
            raw_punch      INTEGER,
            raw_status     INTEGER,
            source         TEXT NOT NULL DEFAULT 'device',
            received_at    TEXT NOT NULL,
            created_at     TEXT NOT NULL,
            UNIQUE (device_id, device_user_id, punched_at))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_time_punches_emp_date "
                    "ON time_punches(employee_id, local_date)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_time_punches_device "
                    "ON time_punches(device_id, punched_at)")
        # A link table, not a column on hr_employees: the enrolment number
        # belongs to the device, and two sites both starting at 1 is normal.
        cur.execute("""CREATE TABLE IF NOT EXISTS time_device_users (
            id             INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            device_id      INTEGER NOT NULL,
            device_user_id TEXT NOT NULL,
            employee_id    INTEGER,
            device_name    TEXT,
            created_at     TEXT NOT NULL,
            updated_at     TEXT,
            UNIQUE (device_id, device_user_id))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tdu_employee "
                    "ON time_device_users(employee_id)")
        # 180: what a normal working day is — punch times mean nothing without
        # a start time, a grace period and a set of working days. No default
        # row is seeded: this function runs on every boot, so it must not
        # INSERT anything. Derivation falls back to module constants.
        cur.execute("""CREATE TABLE IF NOT EXISTS work_schedules (
            id                 INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            name               TEXT NOT NULL,
            is_default         INTEGER NOT NULL DEFAULT 0,
            start_time         TEXT NOT NULL DEFAULT '08:00',
            end_time           TEXT NOT NULL DEFAULT '17:00',
            break_minutes      INTEGER NOT NULL DEFAULT 0,
            grace_minutes      INTEGER NOT NULL DEFAULT 15,
            min_hours_full_day DOUBLE PRECISION NOT NULL DEFAULT 6,
            workdays           TEXT NOT NULL DEFAULT '1,2,3,4,5',
            crosses_midnight   INTEGER NOT NULL DEFAULT 0,
            archived_at        TEXT,
            created_at         TEXT NOT NULL,
            updated_at         TEXT)""")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "work_schedule_id INTEGER")
        # 181: a row remembers who wrote it. hr_attendance is
        # UNIQUE(employee_id, date), so a derived day and a typed day compete
        # for the same row, and `source` is what stops the clock overwriting a
        # manager's correction. It DEFAULTS to 'manual', so every row already
        # on this tenant is protected without a backfill — which is the whole
        # reason this migration has no marker guard and needs none.
        cur.execute("ALTER TABLE hr_attendance ADD COLUMN IF NOT EXISTS "
                    "source TEXT NOT NULL DEFAULT 'manual'")
        cur.execute("ALTER TABLE hr_attendance ADD COLUMN IF NOT EXISTS "
                    "first_in TEXT")
        cur.execute("ALTER TABLE hr_attendance ADD COLUMN IF NOT EXISTS "
                    "last_out TEXT")
        cur.execute("ALTER TABLE hr_attendance ADD COLUMN IF NOT EXISTS "
                    "device_hours DOUBLE PRECISION")
        cur.execute("ALTER TABLE hr_attendance ADD COLUMN IF NOT EXISTS "
                    "punch_count INTEGER NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_attendance ADD COLUMN IF NOT EXISTS "
                    "needs_review INTEGER NOT NULL DEFAULT 0")
        # 184: the employee pay profile and the per-line snapshots. Every
        # column defaults to nothing, so no backfill and no marker guard.
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "commute_km DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "overtime_rate DOUBLE PRECISION")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "late_deduction DOUBLE PRECISION")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "attendance_bonus DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "insurance_employee DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "insurance_employer DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "nssf_exempt INTEGER NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "attended_days INTEGER NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "late_days INTEGER NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "transport_allowance DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "attendance_bonus DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "late_deduction DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "insurance_employee DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "insurance_employer DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "advance_recovery DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS "
                    "nssf_exempt INTEGER NOT NULL DEFAULT 0")
        # 185: salary advances, and the account they sit in.
        cur.execute("""CREATE TABLE IF NOT EXISTS hr_salary_advances (
            id                  INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            employee_id         INTEGER NOT NULL REFERENCES hr_employees(id),
            amount              DOUBLE PRECISION NOT NULL,
            currency            TEXT NOT NULL DEFAULT 'USD',
            paid_at             TEXT NOT NULL,
            payment_method      TEXT,
            bank_account_id     INTEGER,
            note                TEXT,
            status              TEXT NOT NULL DEFAULT 'open',
            recovered_in_run_id INTEGER REFERENCES hr_payroll_runs(id),
            created_by          INTEGER,
            created_at          TEXT NOT NULL,
            voided_at           TEXT,
            void_reason         TEXT)""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_salary_advances_emp "
                    "ON hr_salary_advances(employee_id, status)")
        cur.execute(
            "INSERT INTO chart_of_accounts "
            "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
            "VALUES ('1260','Advances to Employees','Asset','Current Asset','debit',1,1,"
            "to_char(now(),'YYYY-MM-DD HH24:MI:SS')) ON CONFLICT (code) DO NOTHING")
        cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                    "VALUES ('employee_advance','1260',now()::text) "
                    "ON CONFLICT (role) DO NOTHING")
        # 183: local vs foreign purchases. Both columns default to the
        # existing behaviour, so no backfill.
        cur.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS "
                    "is_foreign INTEGER NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS "
                    "origin TEXT NOT NULL DEFAULT 'local'")
        # The permission grant is an INSERT, and this function runs on EVERY
        # boot for EVERY tenant --- so it is marker-guarded, the way the
        # fixed_assets backfill had to be. Without the guard an admin who
        # unticked foreign_purchases for a role would get it re-granted on the
        # next deploy (ON CONFLICT DO NOTHING only protects rows that still
        # exist; a deleted row is not a conflict).
        #
        # It lives HERE and not only in _seed_roles_and_admin because the seed
        # runs for `public` alone --- upgrade_all_tenant_schemas calls only
        # this function --- so a grant made in the seed never reaches a tenant
        # that already exists.
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='183c_foreign_purchases_capability'")
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO role_permissions "
                "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
                "SELECT role_id, 'foreign_purchases', "
                "       can_view, can_create, can_edit, can_delete, can_approve "
                "  FROM role_permissions WHERE module = 'purchases' "
                "ON CONFLICT (role_id, module) DO NOTHING")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('183c_foreign_purchases_capability', "
                        "        now()::text)")
        # 187: per-weekday hours on a schedule, and an employee's Saturday rota.
        cur.execute("ALTER TABLE work_schedules ADD COLUMN IF NOT EXISTS "
                    "day_overrides TEXT")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "saturday_rota TEXT")
        cur.execute("ALTER TABLE hr_employees ADD COLUMN IF NOT EXISTS "
                    "saturday_rota_anchor TEXT")
        # 197: a customer payment can be voided (see the SQLite chain).
        cur.execute("ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS voided_at TEXT")
        cur.execute("ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS voided_by INTEGER")
        cur.execute("ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS void_reason TEXT")
        # 196: an invoice that takes its goods out of stock.
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS stock_deducted_at TEXT")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS stock_warehouse_id INTEGER")
        cur.execute("ALTER TABLE invoice_items ADD COLUMN IF NOT EXISTS stock_quantity DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE invoice_items ADD COLUMN IF NOT EXISTS stock_unit_cost DOUBLE PRECISION NOT NULL DEFAULT 0")
        # 195: returns --- credit notes, debit notes, customer/supplier credit.
        for _stmt in """
            CREATE TABLE IF NOT EXISTS sales_returns (
                id                 INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                return_number      TEXT,
                invoice_id         INTEGER NOT NULL,
                client_id          INTEGER,
                branch_id          INTEGER,
                return_date        TEXT    NOT NULL,
                reason             TEXT,
                subtotal           DOUBLE PRECISION NOT NULL DEFAULT 0,
                tax_total          DOUBLE PRECISION NOT NULL DEFAULT 0,
                total              DOUBLE PRECISION NOT NULL DEFAULT 0,
                applied_to_invoice DOUBLE PRECISION NOT NULL DEFAULT 0,
                refunded           DOUBLE PRECISION NOT NULL DEFAULT 0,
                credited           DOUBLE PRECISION NOT NULL DEFAULT 0,
                refund_method      TEXT,
                bank_account_id    INTEGER,
                cash_drawer_id     INTEGER,
                invoice_payment_id INTEGER,
                restock_value      DOUBLE PRECISION NOT NULL DEFAULT 0,
                writeoff_value     DOUBLE PRECISION NOT NULL DEFAULT 0,
                created_by         INTEGER,
                created_at         TEXT    NOT NULL,
                voided_at          TEXT,
                void_reason        TEXT)
            ;;
            CREATE TABLE IF NOT EXISTS sales_return_items (
                id              INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                return_id       INTEGER NOT NULL,
                invoice_item_id INTEGER,
                inventory_id    INTEGER,
                name            TEXT    NOT NULL,
                unit            TEXT,
                quantity        DOUBLE PRECISION NOT NULL,
                unit_net        DOUBLE PRECISION NOT NULL DEFAULT 0,
                net             DOUBLE PRECISION NOT NULL DEFAULT 0,
                tax_amount      DOUBLE PRECISION NOT NULL DEFAULT 0,
                condition       TEXT    NOT NULL DEFAULT 'none',
                stock_quantity  DOUBLE PRECISION NOT NULL DEFAULT 0,
                unit_cost       DOUBLE PRECISION NOT NULL DEFAULT 0)
            ;;
            CREATE TABLE IF NOT EXISTS purchase_returns (
                id                  INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                return_number       TEXT,
                purchase_id         INTEGER NOT NULL,
                supplier            TEXT,
                supplier_id         INTEGER,
                warehouse_id        INTEGER,
                return_date         TEXT    NOT NULL,
                reason              TEXT,
                subtotal            DOUBLE PRECISION NOT NULL DEFAULT 0,
                tax_total           DOUBLE PRECISION NOT NULL DEFAULT 0,
                total               DOUBLE PRECISION NOT NULL DEFAULT 0,
                applied_to_purchase DOUBLE PRECISION NOT NULL DEFAULT 0,
                refunded            DOUBLE PRECISION NOT NULL DEFAULT 0,
                credited            DOUBLE PRECISION NOT NULL DEFAULT 0,
                refund_method       TEXT,
                bank_account_id     INTEGER,
                purchase_payment_id INTEGER,
                inventory_value     DOUBLE PRECISION NOT NULL DEFAULT 0,
                unrecovered_cost    DOUBLE PRECISION NOT NULL DEFAULT 0,
                created_by          INTEGER,
                created_at          TEXT    NOT NULL,
                voided_at           TEXT,
                void_reason         TEXT)
            ;;
            CREATE TABLE IF NOT EXISTS purchase_return_items (
                id               INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                return_id        INTEGER NOT NULL,
                purchase_item_id INTEGER,
                inventory_id     INTEGER,
                name             TEXT    NOT NULL,
                quantity         DOUBLE PRECISION NOT NULL,
                unit_price       DOUBLE PRECISION NOT NULL DEFAULT 0,
                net              DOUBLE PRECISION NOT NULL DEFAULT 0,
                tax_amount       DOUBLE PRECISION NOT NULL DEFAULT 0,
                landed_unit_cost DOUBLE PRECISION NOT NULL DEFAULT 0)
            ;;
            CREATE TABLE IF NOT EXISTS customer_credits (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                client_id   INTEGER NOT NULL,
                amount      DOUBLE PRECISION NOT NULL,
                source_type TEXT    NOT NULL,
                source_id   INTEGER,
                note        TEXT,
                created_by  INTEGER,
                created_at  TEXT    NOT NULL)
            ;;
            CREATE TABLE IF NOT EXISTS supplier_credits (
                id          INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                supplier    TEXT    NOT NULL,
                supplier_id INTEGER,
                amount      DOUBLE PRECISION NOT NULL,
                source_type TEXT    NOT NULL,
                source_id   INTEGER,
                note        TEXT,
                created_by  INTEGER,
                created_at  TEXT    NOT NULL)
            ;;
            CREATE INDEX IF NOT EXISTS idx_sales_returns_invoice ON sales_returns(invoice_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_sales_return_items_return ON sales_return_items(return_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_purchase_returns_purchase ON purchase_returns(purchase_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_purchase_return_items_return ON purchase_return_items(return_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_customer_credits_client ON customer_credits(client_id)
            ;;
            CREATE INDEX IF NOT EXISTS idx_supplier_credits_supplier ON supplier_credits(supplier_id)
""".split(";;"):
            if _stmt.strip():
                cur.execute(_stmt)
        for _code, _name, _type, _sub, _nb in (
                ("2410", "Customer Credit Balances", "Liability", "Current Liability", "credit"),
                ("6940", "Inventory Write-offs", "Expense", "Other Expense", "debit")):
            cur.execute(
                "INSERT INTO chart_of_accounts "
                "(code, name, type, subtype, normal_balance, is_system, is_active, created_at) "
                "VALUES (%s,%s,%s,%s,%s,1,1,now()::text) ON CONFLICT (code) DO NOTHING",
                (_code, _name, _type, _sub, _nb))
        for _r, _c in (("customer_credit", "2410"), ("stock_loss", "6940")):
            cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                        "VALUES (%s,%s,now()::text) ON CONFLICT (role) DO NOTHING", (_r, _c))
        cur.execute("SELECT 1 FROM schema_migrations WHERE name='195c_returns_permission'")
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO role_permissions "
                "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
                "SELECT role_id, 'returns', can_view, can_create, can_edit, can_delete, can_approve "
                "  FROM role_permissions WHERE module = 'invoices' "
                "ON CONFLICT (role_id, module) DO NOTHING")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('195c_returns_permission', now()::text)")
        # 194: expenses owed and paid off over time.
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS "
                    "on_credit INTEGER NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS "
                    "paid_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS payee TEXT")
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS due_date TEXT")
        cur.execute("""CREATE TABLE IF NOT EXISTS expense_payments (
            id              INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            expense_id      INTEGER NOT NULL,
            amount          DOUBLE PRECISION NOT NULL,
            method          TEXT DEFAULT 'Cash',
            bank_account_id INTEGER,
            cash_drawer_id  INTEGER,
            note            TEXT,
            paid_at         TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            created_by      INTEGER,
            voided_at       TEXT,
            void_reason     TEXT)""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_expense_payments_expense "
                    "ON expense_payments(expense_id)")
        # 193: what a line's quantity counts.
        cur.execute("ALTER TABLE invoice_items ADD COLUMN IF NOT EXISTS unit TEXT")
        cur.execute("ALTER TABLE quotation_items ADD COLUMN IF NOT EXISTS unit TEXT")
        # 192: a discount on the whole invoice or quotation.
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS discount_type TEXT")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS discount_value DOUBLE PRECISION")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS discount_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS txn_discount_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS discount_type TEXT")
        cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS discount_value DOUBLE PRECISION")
        cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS discount_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS txn_discount_total DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE invoice_items ADD COLUMN IF NOT EXISTS doc_discount DOUBLE PRECISION NOT NULL DEFAULT 0")
        cur.execute("ALTER TABLE quotation_items ADD COLUMN IF NOT EXISTS doc_discount DOUBLE PRECISION NOT NULL DEFAULT 0")
        # 191: who may read the Profit Summary (see the SQLite chain).
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='191_profit_report_capability'")
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO role_permissions "
                "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
                "SELECT DISTINCT r.id, 'profit_report', 1, 0, 0, 0, 0 FROM roles r "
                " LEFT JOIN role_permissions rp ON rp.role_id = r.id AND rp.module = 'accounting' "
                " WHERE r.name = 'Business Owner' OR rp.can_view = 1 "
                "ON CONFLICT (role_id, module) DO NOTHING")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('191_profit_report_capability', now()::text)")
        # 190: an employee can be paid on their own, before the run.
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS paid_at TEXT")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS paid_by INTEGER")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS payment_method TEXT")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS bank_account_id INTEGER")
        cur.execute("ALTER TABLE hr_payroll_lines ADD COLUMN IF NOT EXISTS paid_expense_id INTEGER")
        # 189: turnover not subject to VAT has its own role (default chart
        # keeps it with the rest; ensure_current re-points a Lebanese tenant).
        for _r, _c in (("revenue_exempt", "4000"), ("service_revenue_exempt", "4100")):
            cur.execute("INSERT INTO account_roles (role, code, updated_at) "
                        "VALUES (%s,%s,now()::text) ON CONFLICT (role) DO NOTHING",
                        (_r, _c))
        # 188: a reclassification's link to the entry it corrects.
        cur.execute("ALTER TABLE journal_entries ADD COLUMN IF NOT EXISTS "
                    "reclassifies_id INTEGER")
        # 187d: stock wearing a category removed before removal cleared it.
        # Marker-guarded for the same reason as 183c: this runs every boot.
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='187d_clear_removed_inventory_categories'")
        if not cur.fetchone():
            cur.execute(
                "UPDATE inventory SET category = NULL WHERE category IN "
                "(SELECT name FROM categories WHERE domain = 'inventory' "
                "   AND archived_at IS NOT NULL)")
            cur.execute(
                "UPDATE products SET category = NULL WHERE category IN "
                "(SELECT name FROM categories WHERE domain = 'inventory' "
                "   AND archived_at IS NOT NULL)")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('187d_clear_removed_inventory_categories', "
                        "        now()::text)")
        # 186: the list price beside the charged price on a till line, and
        # the permission to charge something else. Same guard, same reason.
        cur.execute("ALTER TABLE pos_sale_items ADD COLUMN IF NOT EXISTS "
                    "list_price DOUBLE PRECISION")
        cur.execute("SELECT 1 FROM schema_migrations "
                    "WHERE name='186b_pos_price_override_capability'")
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO role_permissions "
                "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
                "SELECT id, 'pos_price_override', 1, 0, 0, 0, 0 FROM roles "
                " WHERE name = 'Business Owner' "
                "ON CONFLICT (role_id, module) DO NOTHING")
            cur.execute("INSERT INTO schema_migrations (name, applied_at) "
                        "VALUES ('186b_pos_price_override_capability', "
                        "        now()::text)")
    raw.commit()


# Tenants that did not reach the current schema on the last
# _init_db_postgres() call. bootstrap.py reads this to decide
# whether the deploy may proceed.
LAST_TENANT_UPGRADE_FAILURES = {}


def _init_db_postgres():
    """PostgreSQL init: apply the baseline once, then run the SHARED seeding
    through a CompatConn so the very same SQL the SQLite path uses is translated."""
    import psycopg
    from psycopg.rows import dict_row
    raw = psycopg.connect(_pg_dsn(), row_factory=dict_row)
    try:
        if not _pg_initialized(raw):
            _apply_pg_baseline(raw)
        _ensure_pg_post_baseline(raw)
        conn = CompatConn(raw, get_dialect("postgres"))
        _seed_roles_and_admin(conn)
        # Same tidy-up as the SQLite chain: a tenant on a statutory chart must
        # not collect default-chart accounts one migration at a time.
        try:
            import chart_lebanon
            chart_lebanon.ensure_current(conn)
            chart_lebanon.reconcile_active(conn)
        except Exception:
            pass
        conn.commit()
    finally:
        raw.close()

    # Every customer owns a full copy of the tables, so the upgrade above — which
    # ran against the default search_path — reached `public` alone. A schema
    # created before a column was added never receives it, and the failure shows
    # up as a 500 on the first write to that table. Upgrading them here means a
    # deploy carries the change to existing customers, not just new ones.
    global LAST_TENANT_UPGRADE_FAILURES
    LAST_TENANT_UPGRADE_FAILURES = {}
    try:
        import tenancy
        if tenancy.IS_SCHEMA_TENANCY:
            result = tenancy.upgrade_all_tenant_schemas()
            if result.get("upgraded"):
                print(f"Tenant schemas upgraded: {', '.join(result['upgraded'])}", flush=True)
            # Recorded as well as printed. This function no longer runs inside a
            # web worker, where swallowing a failure was the right call -- it
            # runs in the release phase, where the caller has to be able to stop
            # the deploy rather than read the log and hope.
            LAST_TENANT_UPGRADE_FAILURES = dict(result.get("failed") or {})
            for slug, err in LAST_TENANT_UPGRADE_FAILURES.items():
                print(f"WARNING: tenant {slug} upgrade failed: {err}", flush=True)
    except Exception as e:
        print(f"WARNING: tenant schema upgrade skipped: {e}", flush=True)
        LAST_TENANT_UPGRADE_FAILURES = {"*": str(e)[:200]}

    print("Database initialized (postgres).")


def init_db():
    """Create the schema (if needed) and seed roles + admin for whichever backend
    DB_BACKEND selects. SQLite replays its migration chain; PostgreSQL applies the
    squashed baseline (docs/SAAS_ARCHITECTURE.md §6)."""
    if DB_BACKEND not in ("sqlite", "sqlite3"):
        return _init_db_postgres()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    c = conn.cursor()

    # Core tables (CREATE IF NOT EXISTS — safe to run every startup)
    c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name     TEXT,
            role          TEXT DEFAULT 'admin',
            created_at    TEXT
        );

        CREATE TABLE IF NOT EXISTS clients (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            company    TEXT,
            phone      TEXT,
            email      TEXT,
            address    TEXT,
            type       TEXT DEFAULT 'private',
            notes      TEXT,
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS projects (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            name             TEXT NOT NULL,
            client_id        INTEGER REFERENCES clients(id),
            location         TEXT,
            status           TEXT DEFAULT 'Inquiry',
            start_date       TEXT,
            end_date         TEXT,
            estimated_cost   REAL DEFAULT 0,
            actual_cost      REAL DEFAULT 0,
            expected_revenue REAL DEFAULT 0,
            source_quotation_id INTEGER REFERENCES quotations(id),
            description      TEXT,
            created_at       TEXT
        );

        CREATE TABLE IF NOT EXISTS quotations (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            quote_number TEXT UNIQUE NOT NULL,
            project_id   INTEGER REFERENCES projects(id),
            client_id    INTEGER REFERENCES clients(id),
            lead_id      INTEGER REFERENCES crm_leads(id),
            project_name TEXT DEFAULT NULL,
            status       TEXT DEFAULT 'Draft',
            notes        TEXT,
            total        REAL DEFAULT 0,
            created_at   TEXT
        );

        CREATE TABLE IF NOT EXISTS quotation_items (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            quotation_id INTEGER NOT NULL REFERENCES quotations(id) ON DELETE CASCADE,
            name         TEXT NOT NULL,
            quantity     REAL DEFAULT 1,
            unit_price   REAL DEFAULT 0,
            total        REAL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS invoices (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_number TEXT UNIQUE NOT NULL,
            quotation_id   INTEGER REFERENCES quotations(id),
            project_id     INTEGER REFERENCES projects(id),
            client_id      INTEGER REFERENCES clients(id),
            amount         REAL DEFAULT 0,
            due_date       TEXT,
            notes          TEXT,
            version        INTEGER NOT NULL DEFAULT 1,
            voided_at      TEXT DEFAULT NULL,
            void_reason    TEXT DEFAULT NULL,
            created_at     TEXT
        );

        CREATE TABLE IF NOT EXISTS invoice_payments (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id       INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            amount           REAL NOT NULL,
            method           TEXT DEFAULT 'Cash',
            note             TEXT,
            idempotency_key  TEXT DEFAULT NULL,
            paid_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS invoice_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            name       TEXT NOT NULL,
            quantity   REAL NOT NULL DEFAULT 1,
            unit_price REAL NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS inventory (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            category   TEXT,
            quantity   REAL DEFAULT 0,
            min_stock  REAL DEFAULT 0,
            unit_cost  REAL DEFAULT 0,
            supplier   TEXT,
            unit       TEXT DEFAULT 'pcs',
            created_at TEXT
        );

        CREATE TABLE IF NOT EXISTS stock_movements (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            inventory_id INTEGER NOT NULL REFERENCES inventory(id) ON DELETE CASCADE,
            type         TEXT NOT NULL,
            delta        REAL NOT NULL,
            qty_before   REAL NOT NULL,
            qty_after    REAL NOT NULL,
            reference    TEXT,
            note         TEXT,
            created_at   TEXT
        );

        CREATE TABLE IF NOT EXISTS expenses (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id  INTEGER REFERENCES projects(id),
            category    TEXT NOT NULL,
            description TEXT,
            amount      REAL DEFAULT 0,
            date        TEXT,
            created_at  TEXT
        );

        CREATE TABLE IF NOT EXISTS purchases (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            po_number        TEXT UNIQUE NOT NULL,
            supplier         TEXT NOT NULL,
            supplier_id      INTEGER REFERENCES suppliers(id),
            inventory_id     INTEGER REFERENCES inventory(id),
            product_name     TEXT NOT NULL,
            category         TEXT,
            quantity         REAL NOT NULL,
            unit_cost        REAL DEFAULT 0,
            additional_costs REAL DEFAULT 0,
            status           TEXT DEFAULT 'Ordered',
            stock_updated    INTEGER DEFAULT 0,
            expense_recorded INTEGER DEFAULT 0,
            notes            TEXT,
            ordered_at       TEXT,
            received_at      TEXT,
            paid_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS suppliers (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            name               TEXT NOT NULL,
            contact_name       TEXT,
            phone              TEXT,
            email              TEXT,
            payment_terms_days INTEGER DEFAULT 30,
            notes              TEXT,
            deleted_at         TEXT,
            created_at         TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER,
            username   TEXT,
            action     TEXT NOT NULL,
            module     TEXT NOT NULL,
            record_id  INTEGER,
            record_ref TEXT,
            detail     TEXT,
            created_at TEXT NOT NULL,
            -- Tamper-evident hash chain: row_hash = SHA-256(prev_hash + content).
            -- Editing or deleting any row breaks the chain from that point, which
            -- GET /api/audit/verify detects and pinpoints. NULL on legacy rows
            -- created before the feature.
            prev_hash  TEXT,
            row_hash   TEXT
        );

        CREATE TABLE IF NOT EXISTS login_attempts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ip           TEXT NOT NULL,
            attempted_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS accounting_periods (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            year      INTEGER NOT NULL,
            month     INTEGER NOT NULL,
            locked_at TEXT,
            locked_by TEXT,
            UNIQUE(year, month)
        );

        CREATE TABLE IF NOT EXISTS period_snapshots (
            year          INTEGER NOT NULL,
            month         INTEGER NOT NULL,
            income        REAL    NOT NULL DEFAULT 0,
            expenses      REAL    NOT NULL DEFAULT 0,
            profit        REAL    NOT NULL DEFAULT 0,
            payment_count INTEGER NOT NULL DEFAULT 0,
            expense_count INTEGER NOT NULL DEFAULT 0,
            locked_at     TEXT    NOT NULL,
            locked_by     TEXT,
            PRIMARY KEY (year, month)
        );

        CREATE TABLE IF NOT EXISTS roles (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT UNIQUE NOT NULL,
            description TEXT,
            color       TEXT DEFAULT '#6B7280',
            is_system   INTEGER DEFAULT 0,
            is_admin    INTEGER DEFAULT 0,
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS role_permissions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            role_id     INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            module      TEXT NOT NULL,
            can_view    INTEGER DEFAULT 0,
            can_create  INTEGER DEFAULT 0,
            can_edit    INTEGER DEFAULT 0,
            can_delete  INTEGER DEFAULT 0,
            can_approve INTEGER DEFAULT 0,
            UNIQUE(role_id, module)
        );

        CREATE TABLE IF NOT EXISTS user_sessions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id),
            jti         TEXT UNIQUE NOT NULL,
            ip_address  TEXT,
            user_agent  TEXT,
            created_at  TEXT NOT NULL,
            last_active TEXT NOT NULL,
            expires_at  TEXT NOT NULL,
            revoked     INTEGER DEFAULT 0
        );
    """)

    # Indexes (all IF NOT EXISTS — safe to repeat)
    c.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_idempotency
            ON invoice_payments(idempotency_key) WHERE idempotency_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_login_attempts_ip     ON login_attempts(ip, attempted_at);
        CREATE INDEX IF NOT EXISTS idx_invoices_client_id    ON invoices(client_id);
        CREATE INDEX IF NOT EXISTS idx_invoices_project_id   ON invoices(project_id);
        CREATE INDEX IF NOT EXISTS idx_invoice_payments_inv  ON invoice_payments(invoice_id);
        CREATE INDEX IF NOT EXISTS idx_invoice_items_inv     ON invoice_items(invoice_id);
        CREATE INDEX IF NOT EXISTS idx_quotation_items_quote ON quotation_items(quotation_id);
        CREATE INDEX IF NOT EXISTS idx_expenses_project_id   ON expenses(project_id);
        CREATE INDEX IF NOT EXISTS idx_stock_movements_item  ON stock_movements(inventory_id);
        CREATE INDEX IF NOT EXISTS idx_purchases_supplier    ON purchases(supplier);
        CREATE INDEX IF NOT EXISTS idx_purchases_supplier_id ON purchases(supplier_id);
        CREATE INDEX IF NOT EXISTS idx_audit_log_module      ON audit_log(module);
        CREATE INDEX IF NOT EXISTS idx_audit_log_created_at  ON audit_log(created_at);
        CREATE INDEX IF NOT EXISTS idx_audit_log_action      ON audit_log(action);
        CREATE INDEX IF NOT EXISTS idx_audit_log_username    ON audit_log(username);
        CREATE INDEX IF NOT EXISTS idx_sessions_user         ON user_sessions(user_id);
        CREATE INDEX IF NOT EXISTS idx_sessions_jti          ON user_sessions(jti);
        CREATE INDEX IF NOT EXISTS idx_sessions_revoked      ON user_sessions(revoked);
        CREATE INDEX IF NOT EXISTS idx_roles_name            ON roles(name);
    """)

    conn.commit()

    # Apply tracked ALTER TABLE migrations
    _run_migrations(conn, c)

    _seed_roles_and_admin(c)
    _seed_categories(c)

    conn.commit()
    conn.close()
    print("Database initialized.")


# Preset categories per domain — the seed for the owner-editable registry. The
# union of the formerly-hardcoded module arrays, so existing data still matches.
_CATEGORY_SEED = {
    "inventory": ["Equipment", "Materials", "Safety", "Tools", "Consumables", "Other"],
    "expense":   ["Labour", "Materials", "Equipment", "Transport", "Subcontractor",
                  "Permits", "Rent", "Utilities", "Salary", "Subscription", "Insurance", "Other"],
    "asset":     ["Vehicles", "Computers", "Machinery", "Furniture", "Buildings",
                  "Office Equipment", "Other"],
    "project":   ["Labour", "Materials", "Equipment", "Transport", "Subcontractor", "Permits", "Other"],
}


def _seed_categories(c):
    """Idempotently seed the per-domain category registry from the presets.
    Shared by the SQLite + PostgreSQL init paths (dialect-translated by the
    wrapper). ON CONFLICT keeps an owner's later edits/removals untouched."""
    from utils import _now
    now = _now()
    for domain, names in _CATEGORY_SEED.items():
        for i, name in enumerate(names):
            c.execute(
                "INSERT INTO categories (domain, name, sort_order, active, created_at) "
                "VALUES (?,?,?,1,?) ON CONFLICT(domain, name) DO NOTHING",
                (domain, name, i, now),
            )


# Role -> account code for the DEFAULT chart. These are exactly the codes the
# constants in accounting.py have always used; the table is the indirection, not
# a change of mind about which account does what.
#
# Three VAT roles rather than one: this chart nets input and output VAT into a
# single control account (2100) and all three therefore point at it, but the
# Lebanese plan separates deductible VAT on charges (4426) from VAT due on
# revenue (4427) with a settlement account (4425). Splitting the role now means
# that chart needs no special case later.
_DEFAULT_ACCOUNT_ROLES = [
    ("cash",              "1000"),
    ("bank",              "1000"),
    ("cash_lbp",          "1010"),
    ("cash_eur",          "1020"),
    ("receivable",        "1100"),
    ("inventory",         "1200"),
    ("supplier_advance",  "1250"),
    ("employee_advance",  "1260"),
    ("prepaid",           "1300"),
    ("accumulated_dep",   "1510"),
    ("payable",           "2000"),
    ("vat_control",       "2100"),
    ("vat_input",         "2100"),
    ("vat_output",        "2100"),
    ("deferred_revenue",  "2400"),
    # Customer credit held for them (a return kept as credit), and damaged
    # returned goods written off.
    ("customer_credit",   "2410"),
    ("stock_loss",        "6940"),
    ("retained_earnings", "3900"),
    ("revenue",           "4000"),
    ("service_revenue",   "4100"),
    # Turnover not subject to VAT. This chart keeps it with the rest; the
    # Lebanese chart points these at 7012 and 7132.
    ("revenue_exempt",    "4000"),
    ("service_revenue_exempt", "4100"),
    ("fx_gain",           "4910"),
    ("cogs",              "5000"),
    ("salaries",          "6000"),
    ("depreciation",      "6300"),
    ("other_expense",     "6900"),
    ("cash_short_over",   "6910"),
    ("fx_loss",           "6920"),
    # Fixed assets: the cost account, and where selling one lands.
    ("fixed_asset",       "1500"),
    ("gain_on_disposal",  "4920"),
    ("loss_on_disposal",  "6930"),
]


def _seed_roles_and_admin(c):
    """Seed system roles, the permission matrix, the dependency-view backfill and
    the superadmin. Shared verbatim by the SQLite and PostgreSQL init paths: `c`
    is any object exposing sqlite3-style ``execute(...).fetchone()`` (a sqlite3
    cursor or a CompatConn), and the SQL it runs is dialect-translated by the
    wrapper. Idempotent — roles guard on existence, permissions use ON CONFLICT,
    the admin is created only when absent."""
    # ── Seed default roles ────────────────────────────────────────────────
    # Every business module. Admin modules (settings/users/roles/audit) are
    # granted explicitly per-role below where relevant.
    MODULES = [
        'dashboard', 'clients', 'projects', 'quotations', 'invoices',
        'inventory', 'purchases', 'suppliers', 'finance', 'expenses',
        'accounting',
        'reports', 'crm', 'planning', 'pos', 'cash', 'manufacturing',
        'assets', 'service',
        # Internal comms — view is broad (granted below to every role so
        # everyone can read announcements addressed to them); create/edit/
        # delete are restricted and granted explicitly per role.
        'announcements',
        # NB: 'hr', 'hr_contracts' and 'recruitment' are NOT in this list —
        # they hold sensitive personnel data and are granted explicitly per
        # role below (HR Manager / Recruiter / Manager / Auditor) rather than
        # blanket-granted to Viewer & Auditor like the rest of MODULES.
    ]

    # Permission shorthands: (view, create, edit, delete, approve)
    _V     = (1, 0, 0, 0, 0)   # read-only
    _VC    = (1, 1, 0, 0, 0)   # + create
    _VCE   = (1, 1, 1, 0, 0)   # + edit
    _VCED  = (1, 1, 1, 1, 0)   # + delete
    _VCEA  = (1, 1, 1, 0, 1)   # + approve (no delete)
    _FULL  = (1, 1, 1, 1, 1)   # everything

    default_roles = [
        ('Business Owner',      'Highest rank — full administration across ALL branches: staff, roles, settings and consolidated reports; cannot change which modules are installed', '#0F766E', 1),
        ('Branch Manager',      'Runs one branch — full control of sales, operations, finance, HR and reports for their own branch only', '#4F46E5', 1),
        ('Manager',             'Oversee all business operations with approvals',  '#7C3AED', 1),
        ('Finance Manager',     'Full finance, invoicing and expense authority',   '#059669', 1),
        ('Accountant',          'Day-to-day finance, invoices and expenses',       '#10B981', 1),
        ('Sales Manager',       'Lead the sales pipeline, clients and CRM',        '#2563EB', 1),
        ('Sales',               'Handle clients, quotations and CRM entries',      '#3B82F6', 1),
        ('Cashier',             'Operate the POS register and reconcile the cash drawer', '#0EA5E9', 1),
        ('Project Manager',     'Run projects and the planning board',             '#0891B2', 1),
        ('Operations Manager',  'Projects, planning, inventory and procurement',   '#EA580C', 1),
        ('HR Manager',          'People management — employees, departments, leave, contracts, payroll, recruitment','#0D9488', 1),
        ('Recruiter',           'Run the recruitment pipeline — positions, applicants and interviews', '#14B8A6', 1),
        ('Procurement Officer', 'Purchasing, suppliers and stock intake',          '#D97706', 1),
        ('Inventory',           'Stock control and purchase orders',               '#F59E0B', 1),
        ('Production Manager',  'Run manufacturing — BOMs, production orders and material consumption', '#9333EA', 1),
        ('CRM Specialist',      'Manage leads, deals and customer relationships',  '#DB2777', 1),
        ('Auditor',             'Read-only visibility across all data and audit',  '#475569', 1),
        ('Viewer',              'Read-only access to all business modules',        '#6B7280', 1),
    ]
    for name, desc, color, is_sys in default_roles:
        existing = c.execute("SELECT id FROM roles WHERE name=?", (name,)).fetchone()
        if not existing:
            c.execute(
                "INSERT INTO roles (name, description, color, is_system, created_at) VALUES (?,?,?,?,datetime('now'))",
                (name, desc, color, is_sys)
            )

    # The "Business Owner" role is admin-tier: it reaches every administrative
    # surface (users/roles/settings/audit/backups) WITHOUT being a vendor
    # superadmin. The is_admin flag is what elevates it above ordinary RBAC
    # roles (see permissions.require_admin); the module marketplace stays
    # superadmin-only. Set here (not via the roles API) so it can't be granted
    # by a customer.
    c.execute("UPDATE roles SET is_admin=1 WHERE name='Business Owner'")

    def _set_perm(role_name, module, v=0, cr=0, ed=0, dl=0, ap=0):
        row = c.execute("SELECT id FROM roles WHERE name=?", (role_name,)).fetchone()
        if not row:
            return
        c.execute("""
            INSERT INTO role_permissions (role_id, module, can_view, can_create, can_edit, can_delete, can_approve)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(role_id, module) DO NOTHING
        """, (row[0], module, v, cr, ed, dl, ap))

    # Permission matrix — module → permission tuple. Modules omitted for a role
    # grant no access. These are sensible defaults so admins rarely need to
    # build a custom role from scratch.
    ROLE_PERMS = {
        # Branch Manager — the per-branch counterpart of the Business Owner.
        # Full control of every operational module, but NOT admin-tier (is_admin
        # stays 0), so branch_access scopes everything they see and do to their
        # own home branch. Branch/warehouse CREATION and the install-level admin
        # surfaces (users/roles/settings/audit) stay with the Business Owner —
        # warehouses is view-only here so creating new branches is owner-only.
        'Branch Manager': {
            'dashboard': _V,
            'clients': _FULL, 'projects': _FULL, 'quotations': _FULL, 'invoices': _FULL,
            'pos': _FULL, 'cash': _FULL, 'crm': _FULL, 'planning': _FULL,
            'inventory': _FULL, 'purchases': _FULL, 'suppliers': _FULL, 'warehouses': _V,
            'manufacturing': _FULL, 'assets': _FULL,
            'finance': _FULL, 'expenses': _FULL, 'accounting': _FULL, 'reports': _V,
            'hr': _FULL, 'hr_contracts': _FULL, 'recruitment': _FULL, 'hr_activities': _FULL,
            'announcements': _V,
            # Manage their OWN branch's staff accounts: view/create/edit (no
            # delete). Strictly scoped in routers/users.py — they can never see
            # or touch users in another branch, nor create owners/superadmins.
            'users': _VCE,
        },
        'Manager': {
            'dashboard': _V, 'clients': _VCEA, 'projects': _VCEA, 'quotations': _VCEA,
            'invoices': _VCEA, 'suppliers': _VCEA, 'crm': _VCEA, 'planning': _VCEA,
            'inventory': _V, 'purchases': _V, 'finance': _V, 'expenses': _V, 'reports': _V,
            'pos': _VCED, 'cash': _VCED, 'manufacturing': _V, 'assets': _V, 'accounting': _V,
        },
        'Finance Manager': {
            'dashboard': _V, 'finance': _FULL, 'expenses': _FULL, 'invoices': _VCEA,
            'reports': _V, 'clients': _V, 'projects': _V, 'quotations': _V, 'purchases': _V,
            'cash': _FULL, 'pos': _V, 'assets': _FULL, 'accounting': _FULL,
        },
        'Accountant': {
            'dashboard': _V, 'clients': _V, 'projects': _V, 'quotations': _V,
            'invoices': _VCE, 'finance': _VCE, 'expenses': _VCE, 'purchases': _V, 'reports': _V,
            'cash': _VCE, 'pos': _V, 'assets': _VCE, 'accounting': _VCE,
        },
        'Sales Manager': {
            'dashboard': _V, 'clients': _VCED, 'quotations': _VCEA, 'invoices': _VCE,
            'crm': _VCEA, 'projects': _V, 'reports': _V, 'pos': _VCED, 'cash': _VCE,
        },
        'Sales': {
            'dashboard': _V, 'clients': _VCE, 'projects': _V, 'quotations': _VCE,
            'invoices': _V, 'crm': _VC, 'pos': _VC,
        },
        'Cashier': {
            'dashboard': _V, 'pos': _VCE, 'cash': _VCE,
            'clients': _VC, 'invoices': _V, 'inventory': _V,
        },
        'Project Manager': {
            'dashboard': _V, 'service': _VCE, 'projects': _VCEA, 'planning': _FULL, 'clients': _V,
            'quotations': _V, 'invoices': _V, 'expenses': _VC, 'reports': _V,
        },
        'Operations Manager': {
            'dashboard': _V, 'service': _VCED, 'projects': _VCE, 'planning': _VCE, 'inventory': _VCE,
            'purchases': _VCE, 'suppliers': _VCE, 'reports': _V, 'pos': _VCED,
            'manufacturing': _VCED, 'cash': _VCE, 'assets': _VCE,
        },
        'HR Manager': {
            'dashboard': _V, 'hr': _FULL, 'hr_contracts': _FULL, 'recruitment': _FULL,
            'hr_activities': _FULL, 'reports': _V,
        },
        'Recruiter': {
            # Read-only on existing employees (so the recruiter can see who
            # they're hiring into), full control over the recruitment pipeline.
            # No payroll / contract access.
            'dashboard': _V, 'recruitment': _FULL, 'hr': _V,
            'hr_activities': _FULL,
        },
        'Procurement Officer': {
            'dashboard': _V, 'purchases': _VCEA, 'suppliers': _VCED, 'inventory': _VCE,
            'expenses': _V, 'manufacturing': _V,
        },
        'Inventory': {
            'dashboard': _V, 'inventory': _VCE, 'purchases': _VCE, 'suppliers': _VCE,
            'manufacturing': _VCE,
        },
        'Production Manager': {
            'dashboard': _V, 'manufacturing': _VCED, 'inventory': _VCE,
            'purchases': _V, 'planning': _V, 'reports': _V,
        },
        'CRM Specialist': {
            'dashboard': _V, 'crm': _VCED, 'clients': _VCE, 'quotations': _V,
        },
    }

    # Business Owner spans every module uniformly; Viewer & Auditor read-only.
    for mod in MODULES:
        _set_perm('Business Owner', mod, *_FULL)
        _set_perm('Viewer',         mod, *_V)
        _set_perm('Auditor',        mod, *_V)
    _set_perm('Auditor', 'audit', *_V)   # Auditor may also read the audit trail

    # Business Owner is full-admin minus modules — give it the admin-area
    # permissions too so the admin UIs (users/roles/settings/audit) light up.
    # Backend access is governed by require_admin (admin-tier); these rows make
    # the frontend `can()` checks agree.
    for amod in ('settings', 'users', 'roles', 'audit'):
        _set_perm('Business Owner', amod, *_FULL)

    for role_name, perms in ROLE_PERMS.items():
        for mod, tup in perms.items():
            _set_perm(role_name, mod, *tup)

    # What stock COST to buy. Granted explicitly for the same reason HR is,
    # one line below: the blanket loop above hands every MODULES entry to
    # Viewer as well as Auditor, and a general read-only account is precisely
    # what an owner wants kept away from cost prices.
    #
    # Two groups get it. Finance-facing roles, because the ledger cannot hide
    # it anyway — a trial balance with COGS suppressed does not balance, so
    # anyone reading the accounts can see cost regardless. And cost-AUTHORING
    # roles, because purchase orders and BOMs are entered in cost terms:
    # withholding it there does not hide information, it stops the work.
    for _cost_role in ('Business Owner', 'Branch Manager', 'Manager',
                       'Finance Manager', 'Accountant', 'Auditor',
                       'Procurement Officer', 'Inventory',
                       'Production Manager', 'Operations Manager'):
        _set_perm(_cost_role, 'costs', *_V)

    # Purchases from abroad. Seeded as a copy of whatever each role holds on
    # `purchases`, so a fresh install starts exactly where an upgraded one
    # does (migration 183c): nobody restricted until an admin decides to.
    c.execute(
        "INSERT INTO role_permissions "
        "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
        "SELECT role_id, 'foreign_purchases', "
        "       can_view, can_create, can_edit, can_delete, can_approve "
        "  FROM role_permissions WHERE module = 'purchases' "
        "ON CONFLICT(role_id, module) DO NOTHING")

    # Changing a stock item's price at the till. The owner alone (migration
    # 186b says the same for an existing install): every other role rings
    # the list price until somebody decides otherwise in the role editor.
    _set_perm('Business Owner', 'pos_price_override', *_V)

    # Returns: whoever handles invoices (migration 195c says the same).
    c.execute(
        "INSERT INTO role_permissions "
        "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
        "SELECT role_id, 'returns', can_view, can_create, can_edit, can_delete, can_approve "
        "  FROM role_permissions WHERE module = 'invoices' "
        "ON CONFLICT(role_id, module) DO NOTHING")

    # The Profit Summary: the owner, and whoever can open Accounting (the
    # same rule migration 191 applies to an existing install).
    _set_perm('Business Owner', 'profit_report', *_V)
    c.execute(
        "INSERT INTO role_permissions "
        "(role_id, module, can_view, can_create, can_edit, can_delete, can_approve) "
        "SELECT role_id, 'profit_report', 1, 0, 0, 0, 0 "
        "  FROM role_permissions WHERE module = 'accounting' AND can_view = 1 "
        "ON CONFLICT(role_id, module) DO NOTHING")

    # HR holds sensitive data (salaries, contracts, applicant CVs, internal
    # touchpoints) — granted explicitly rather than via the blanket Viewer
    # loop, so general read-only roles do not see it.
    for hr_mod in ('hr', 'hr_contracts', 'recruitment', 'hr_activities'):
        _set_perm('Business Owner', hr_mod, *_FULL)
        _set_perm('Manager',        hr_mod, *_V)
        _set_perm('Auditor',        hr_mod, *_V)

    # Announcements — view broad (every role can see their inbox); publish
    # restricted by default to Admin + Manager. Superadmin can grant create
    # to additional roles via Role Management. `_set_perm` uses ON CONFLICT
    # DO NOTHING, so we insert the elevated permissions FIRST and then fall
    # back to view-only for every other role.
    _set_perm('Manager', 'announcements', *_VCED)
    _set_perm('Business Owner', 'announcements', *_FULL)
    for role_name, _, _, _ in default_roles:
        if role_name in ('Admin', 'Viewer', 'Auditor', 'Manager'):
            continue  # blanket loop above + explicit row already handle these
        _set_perm(role_name, 'announcements', *_V)

    # ── Wire cross-module data dependencies (one-time backfill) ───────────
    # Several screens read data from a *sibling* module. Two failure classes:
    #   • LOAD  — ProjectDetail fetches the inventory list on mount inside a
    #             Promise.all, so a role with projects:view but no
    #             inventory:view gets a hard error opening any project.
    #   • FORM  — the quotation / invoice / purchase / asset / expense editors
    #             populate their selectors from clients, projects, inventory
    #             and suppliers; without view on those the dropdowns are empty
    #             and the record can't be filled in.
    # A role that can reach the owning module must therefore be able to VIEW
    # what that module depends on. We only ADD view; higher permissions are
    # never touched. Guarded by a one-shot flag so it retrofits existing
    # installs exactly once and never overrides an admin's later edits.
    #   trigger 'view'  → dependency fetched on page load (hard error if 403)
    #   trigger 'write' → create/edit form selector (empty if 403)
    if not c.execute(
        "SELECT 1 FROM schema_migrations WHERE name='081_role_dep_view'"
    ).fetchone():
        _dep_rules = [
            ('projects',   'view',  ('inventory',)),
            ('projects',   'write', ('clients',)),
            ('quotations', 'write', ('clients', 'projects', 'inventory')),
            ('invoices',   'write', ('clients', 'projects', 'inventory')),
            ('purchases',  'write', ('suppliers', 'inventory')),
            ('assets',     'write', ('suppliers',)),
            ('expenses',   'write', ('projects',)),
        ]
        for (rid,) in c.execute("SELECT id FROM roles").fetchall():
            # row = (module, can_view, can_create, can_edit)
            perms = {
                row[0]: row
                for row in c.execute(
                    "SELECT module, can_view, can_create, can_edit "
                    "FROM role_permissions WHERE role_id=?", (rid,)
                ).fetchall()
            }
            for module, trigger, deps in _dep_rules:
                p = perms.get(module)
                if not p:
                    continue
                triggered = bool(p[1]) if trigger == 'view' else bool(p[2] or p[3])
                if not triggered:
                    continue
                for dep in deps:
                    c.execute("""
                        INSERT INTO role_permissions
                            (role_id, module, can_view, can_create, can_edit, can_delete, can_approve)
                        VALUES (?,?,1,0,0,0,0)
                        ON CONFLICT(role_id, module) DO UPDATE SET can_view=1
                    """, (rid, dep))
        c.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at) "
            "VALUES ('081_role_dep_view', datetime('now'))"
        )

    # ── Retire the legacy 'Admin' role ───────────────────────────────────
    # Superseded by Business Owner (the real admin-tier, global) + Branch
    # Manager (scoped full-ops). It was a confusing leftover: branch-scoped yet
    # could create branches, and named like an administrator without any
    # user/role/settings access. Reassign anyone still on it — superadmins to
    # Business Owner (they're global anyway), everyone else to Branch Manager
    # (no privilege escalation) — then drop it. Idempotent: a no-op once gone.
    admin_role_row = c.execute("SELECT id FROM roles WHERE name='Admin'").fetchone()
    if admin_role_row:
        admin_rid = admin_role_row[0]
        bm_row = c.execute("SELECT id FROM roles WHERE name='Branch Manager'").fetchone()
        bo_row = c.execute("SELECT id FROM roles WHERE name='Business Owner'").fetchone()
        if bm_row and bo_row:   # only migrate when both targets exist
            c.execute("UPDATE users SET role_id=?, role='Business Owner' "
                      "WHERE role_id=? AND is_superadmin=1", (bo_row[0], admin_rid))
            c.execute("UPDATE users SET role_id=?, role='Branch Manager' "
                      "WHERE role_id=? AND (is_superadmin=0 OR is_superadmin IS NULL)",
                      (bm_row[0], admin_rid))
            c.execute("DELETE FROM role_permissions WHERE role_id=?", (admin_rid,))
            c.execute("DELETE FROM roles WHERE id=?", (admin_rid,))

    # ── Seed admin user ───────────────────────────────────────────────────
    existing_admin = c.execute(
        "SELECT id FROM users WHERE is_superadmin=1 AND deleted_at IS NULL"
    ).fetchone()
    if not existing_admin:
        import secrets, string
        from auth_utils import hash_password
        _alpha = string.ascii_letters + string.digits + "!@#$%^&*"
        admin_password = ''.join(secrets.choice(_alpha) for _ in range(20))
        admin_role = c.execute("SELECT id FROM roles WHERE name='Business Owner'").fetchone()
        c.execute(
            "INSERT INTO users "
            "(username, password_hash, full_name, role, role_id, is_active, is_superadmin, must_change_password, created_at) "
            "VALUES (?,?,?,?,?,1,1,1,datetime('now'))",
            ("admin", hash_password(admin_password),
             "System Admin", "admin", admin_role[0] if admin_role else None)
        )
        print(
            f"\n  *** INITIAL ADMIN PASSWORD (shown once — change immediately): "
            f"{admin_password} ***\n"
        )
    else:
        c.execute("""
            UPDATE users SET is_superadmin=1, is_active=1
            WHERE username='admin' AND (is_superadmin IS NULL OR is_superadmin=0)
        """)
        admin_role = c.execute("SELECT id FROM roles WHERE name='Admin'").fetchone()
        if admin_role:
            c.execute(
                "UPDATE users SET role_id=? WHERE username='admin' AND role_id IS NULL",
                (admin_role[0],)
            )


# NOTE: init_db() is deliberately NOT called here.
#
# It used to be, and importing this module ran the entire schema pass as a side
# effect. Every router imports `get_db` from here and main.py imports every
# router, so `import main` migrated the database -- once per gunicorn worker,
# concurrently, racing on ALTER TABLE locks, before the socket bound. At three
# tenants that was slow; at twenty it is ~11,800 sequential statements against
# a health-check timeout.
#
# Schema work now happens once, in the release phase, before any container
# starts: `bootstrap.py` calls it. Callers that genuinely need a database built
# for them -- the test harness, seed.py, launcher.py, the baseline generator --
# call init_db() explicitly, and always did.
