"""Versioned, idempotent schema migrations for the staff-requests / cancellation / settlement features.

Why a separate package: table and column changes must not happen inside request handlers or module setup().
`ensure(db_path)` runs once per process (called at start-up); each step is applied once and recorded in
`schema_migrations`.  A step whose prerequisite tables do not exist yet is deferred and retried by the next ensure().
Existing rows are never deleted or rewritten except where a step says so (balances re-computation, CHECK relaxation).
"""
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime

from . import ddl

DEFER = 'deferred'
_applied_paths = set()
_lock = threading.Lock()


def _connect(db_path):
    conn = sqlite3.connect(str(db_path), timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=60000')
    return conn


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return {r['name'] for r in conn.execute(f'PRAGMA table_info({table})')}


def _script(conn, text):
    """Run several statements inside the current transaction (executescript would commit it)."""
    for statement in text.split(';'):
        if statement.strip():
            conn.execute(statement)


def _add_columns(conn, table, definitions):
    have = _columns(conn, table)
    for name, ddl in definitions:
        if name not in have:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {ddl}')


@contextmanager
def _atomic(conn):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
    except BaseException:
        conn.execute('ROLLBACK')
        raise
    else:
        conn.execute('COMMIT')


# ------------------------------------------------------------------ steps
def m007_auth_tables(conn):
    _script(conn, ddl.AUTH)


def m008_evaluation_schema(conn):
    _script(conn, ddl.EVALUATION)


def m009_cash_schema(conn):
    _script(conn, ddl.CASH_1)
    _add_columns(conn, 'cash_entries', tuple((name, "TEXT NOT NULL DEFAULT ''") for name in ('cash_source', 'payee', 'payment_method', 'invoice_no')))
    _script(conn, ddl.CASH_2)


def m010_custody_schema(conn):
    _script(conn, ddl.CUSTODY)


def m011_reserve_schema(conn):
    _script(conn, ddl.RESERVE)


def m012_mills_schema(conn):
    _script(conn, ddl.MILLS)


def m013_merchants_schema(conn):
    _script(conn, ddl.MERCHANTS)


def m001_staff_cash_requests(conn):
    _script(conn, '''
    CREATE TABLE IF NOT EXISTS staff_cash_requests(
        id INTEGER PRIMARY KEY,
        employee_id INTEGER NOT NULL REFERENCES employees(id),
        kind TEXT NOT NULL CHECK(kind IN ('advance','review')),
        spending_id INTEGER REFERENCES staff_spending(id),
        amount_cents INTEGER NOT NULL DEFAULT 0,
        purpose TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        decided_at TEXT,
        decided_by TEXT,
        manager_note TEXT NOT NULL DEFAULT '',
        advance_id INTEGER REFERENCES staff_advances(id)
    );
    CREATE INDEX IF NOT EXISTS ix_staff_cash_requests_employee ON staff_cash_requests(employee_id,status);''')
    _add_columns(conn, 'staff_cash_requests', (('cash_entry_id', 'INTEGER REFERENCES cash_entries(id)'),))
    conn.execute('CREATE INDEX IF NOT EXISTS ix_staff_cash_requests_cash_entry ON staff_cash_requests(cash_entry_id)')
    _add_columns(conn, 'staff_cash_requests', (('target_type', "TEXT NOT NULL DEFAULT ''"), ('target_id', 'INTEGER'),
                                                ('target_snapshot', "TEXT NOT NULL DEFAULT '{}'"), ('decision_action', "TEXT NOT NULL DEFAULT ''")))
    conn.execute("UPDATE staff_cash_requests SET target_type=CASE WHEN cash_entry_id IS NOT NULL THEN 'cash' WHEN spending_id IS NOT NULL THEN 'spending' ELSE target_type END WHERE target_type=''")
    conn.execute('UPDATE staff_cash_requests SET target_id=COALESCE(target_id,cash_entry_id,spending_id) WHERE target_id IS NULL')


def m002_review_log(conn):
    _script(conn, '''
    CREATE TABLE IF NOT EXISTS staff_cash_review_log(
        id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL, target_type TEXT NOT NULL,
        target_id INTEGER, action TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '',
        before_json TEXT NOT NULL DEFAULT '{}', after_json TEXT NOT NULL DEFAULT '{}',
        note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS ix_staff_cash_review_log_request ON staff_cash_review_log(request_id,id);''')
    _add_columns(conn, 'staff_cash_review_log', (('old_value', "TEXT NOT NULL DEFAULT '{}'"), ('new_value', "TEXT NOT NULL DEFAULT '{}'"),
                                                  ('actor_name', "TEXT NOT NULL DEFAULT ''"), ('action_at', 'TEXT'), ('cancel_reason', "TEXT NOT NULL DEFAULT ''")))


def m003_cash_cancellation_columns(conn):
    if 'cash_entries' not in _tables(conn):
        return DEFER
    _add_columns(conn, 'cash_entries', (('is_cancelled', 'INTEGER NOT NULL DEFAULT 0'), ('cancelled_at', 'TEXT'),
                                         ('cancelled_by', "TEXT NOT NULL DEFAULT ''"), ('cancel_reason', "TEXT NOT NULL DEFAULT ''")))


def m004_settlement_tables(conn):
    _script(conn, '''
    CREATE TABLE IF NOT EXISTS custody_settlements(id INTEGER PRIMARY KEY, settle_date TEXT NOT NULL, cash_entry_id INTEGER,
        label_year INTEGER NOT NULL, label_month INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, created_by TEXT NOT NULL DEFAULT '');
    CREATE UNIQUE INDEX IF NOT EXISTS idx_custody_settlements_date ON custody_settlements(settle_date);
    CREATE TABLE IF NOT EXISTS cash_period_base(id INTEGER PRIMARY KEY CHECK(id=1), start_date TEXT NOT NULL, opening REAL NOT NULL,
        first_month_id INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '');''')
    _add_columns(conn, 'custody_settlements', (('period_start', 'TEXT'), ('opening', 'REAL'), ('cash_in', 'REAL'),
                                                ('manager_out', 'REAL'), ('custody_out', 'REAL'), ('closing', 'REAL')))
    try:
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_custody_settlements_label ON custody_settlements(label_year,label_month)')
    except sqlite3.IntegrityError:
        pass   # old duplicate labels: the service layer still refuses new duplicates


def m005_seed_period_base(conn):
    """Fill the saved balances of settlements created by older versions (data fix, not schema)."""
    needed = {'cash_months', 'cash_entries', 'staff_advances', 'custody_settlements', 'cash_period_base'}
    if not needed <= _tables(conn):
        return DEFER
    from services.settlement_service import refresh_snapshots
    refresh_snapshots(conn, only_missing=True)


def m006_allow_zero_custody(conn):
    """A cancelled custody / return keeps its row with amount 0; the old CHECK(amount_cents>0) made cancelling impossible."""
    tables = _tables(conn)
    if not {'staff_advances', 'advance_returns'} <= tables:
        return DEFER
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        for table in ('staff_advances', 'advance_returns'):
            row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not row or not re.search(r'"?amount_cents"?\s*>\s*0', row[0]):
                continue
            new_sql = re.sub(r'("?amount_cents"?)\s*>\s*0', r'\1>=0', row[0])
            new_sql = re.sub(r'CREATE TABLE\s+"?%s"?' % table, f'CREATE TABLE {table}__new', new_sql, count=1)
            indexes = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,))]
            with _atomic(conn):
                conn.execute(new_sql)
                conn.execute(f'INSERT INTO {table}__new SELECT * FROM {table}')
                conn.execute(f'DROP TABLE {table}')
                conn.execute(f'ALTER TABLE {table}__new RENAME TO {table}')
                for statement in indexes:
                    conn.execute(statement)
                if conn.execute('PRAGMA foreign_key_check').fetchall():
                    raise sqlite3.IntegrityError('foreign key check failed after rebuilding ' + table)
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


# Execution order = tuple order. The base schemas (007-013) run first so the dependent steps (001-006) find their tables on a
# brand-new database; on an existing database 007-013 only add what is missing (all CREATE ... IF NOT EXISTS).
MIGRATIONS = (
    ('007_auth_tables', m007_auth_tables),
    ('008_evaluation_schema', m008_evaluation_schema),
    ('009_cash_schema', m009_cash_schema),
    ('010_custody_schema', m010_custody_schema),
    ('011_reserve_schema', m011_reserve_schema),
    ('012_mills_schema', m012_mills_schema),
    ('013_merchants_schema', m013_merchants_schema),
    ('001_staff_cash_requests', m001_staff_cash_requests),
    ('002_review_log', m002_review_log),
    ('003_cash_cancellation_columns', m003_cash_cancellation_columns),
    ('004_settlement_tables', m004_settlement_tables),
    ('005_seed_period_base', m005_seed_period_base),
    ('006_allow_zero_custody', m006_allow_zero_custody),
)


# ------------------------------------------------------------------ runner
def run(db_path):
    """Apply every pending migration. Returns {'applied': [...], 'deferred': [...]}."""
    conn = _connect(db_path)
    result = {'applied': [], 'deferred': []}
    try:
        conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)')
        done = {r[0] for r in conn.execute('SELECT version FROM schema_migrations')}
        for version, step in MIGRATIONS:
            if version in done:
                continue
            if step is m006_allow_zero_custody:      # manages its own transaction (needs foreign_keys=OFF outside it)
                outcome = step(conn)
            else:
                with _atomic(conn):
                    outcome = step(conn)
            if outcome == DEFER:
                result['deferred'].append(version)
                continue
            conn.execute('INSERT INTO schema_migrations(version,applied_at) VALUES(?,?)', (version, datetime.now().isoformat(timespec='seconds')))
            result['applied'].append(version)
    finally:
        conn.close()
    return result


def ensure(db_path):
    """Run migrations once per process (retried while some steps are still deferred)."""
    key = str(db_path)
    with _lock:
        if key in _applied_paths:
            return
        result = run(db_path)
        if not result['deferred']:
            _applied_paths.add(key)


def verify(db_path, required):
    """Raise a clear error when a required table is missing (used by module setup(); never alters the schema)."""
    conn = _connect(db_path)
    try:
        missing = sorted(set(required) - _tables(conn))
    finally:
        conn.close()
    if missing:
        raise RuntimeError('جداول ناقصة: ' + ', '.join(missing) + ' — شغّل الترحيل: python -m migrations <مسار smart.db>')
