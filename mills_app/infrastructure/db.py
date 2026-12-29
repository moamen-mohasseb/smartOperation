import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from smart.infrastructure.db.sqlite_uow import open_sqlite

BASE = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("MILLS_DB", str(BASE.parent / "smart.db")))

MILLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS mills_profile(
    terminal_id TEXT PRIMARY KEY, mill_name TEXT NOT NULL, region TEXT DEFAULT '',
    status TEXT DEFAULT 'نشط', created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS upload_batches(
    id TEXT PRIMARY KEY, file_name TEXT, kind TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    inserted INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0, errors TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mill_transactions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, transaction_key TEXT NOT NULL UNIQUE,
    terminal_id TEXT NOT NULL REFERENCES mills_profile(terminal_id), masked_pan TEXT NOT NULL,
    transaction_date TEXT NOT NULL, transaction_day TEXT NOT NULL, amount_cents INTEGER NOT NULL,
    transaction_status TEXT NOT NULL, upload_batch_id TEXT, refnum TEXT, msgtype TEXT,
    entity_id TEXT, local_time TEXT, cardproduct TEXT, issuer TEXT, pcode TEXT, address1 TEXT,
    source_row INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS audit_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, source_row INTEGER,
    terminal_id TEXT, reason TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS mills_settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS import_issues(
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, source_row INTEGER,
    issue_type TEXT NOT NULL, field_name TEXT, field_value TEXT, terminal_id TEXT,
    reason TEXT NOT NULL, original_row TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS import_jobs(
    id TEXT PRIMARY KEY, filename TEXT, kind TEXT, sheet TEXT, status TEXT NOT NULL,
    processed INTEGER DEFAULT 0, total INTEGER DEFAULT 0, inserted INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0, issue_count INTEGER DEFAULT 0,
    error_message TEXT DEFAULT '', started_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_import_issues_batch ON import_issues(batch_id, id);
CREATE INDEX IF NOT EXISTS ix_mills_region ON mills_profile(region, terminal_id);
CREATE INDEX IF NOT EXISTS ix_tx_day ON mill_transactions(transaction_day);
CREATE INDEX IF NOT EXISTS ix_tx_term_day ON mill_transactions(terminal_id, transaction_day);
CREATE INDEX IF NOT EXISTS ix_tx_pan ON mill_transactions(masked_pan);
CREATE INDEX IF NOT EXISTS ix_tx_pan_status_day ON mill_transactions(masked_pan, transaction_status, transaction_day);
CREATE INDEX IF NOT EXISTS ix_tx_alert ON mill_transactions(terminal_id, masked_pan, transaction_day, amount_cents);
CREATE INDEX IF NOT EXISTS ix_tx_batch ON mill_transactions(upload_batch_id);
CREATE INDEX IF NOT EXISTS ix_import_jobs_status ON import_jobs(status);
CREATE TABLE IF NOT EXISTS mill_merchant_links(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    terminal_id TEXT NOT NULL,
    merchant_id INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(terminal_id, merchant_id)
);
CREATE INDEX IF NOT EXISTS ix_mml_terminal ON mill_merchant_links(terminal_id);
CREATE INDEX IF NOT EXISTS ix_mml_merchant ON mill_merchant_links(merchant_id);
"""

EXTRA_MILLS = [
    ("CO000311", "كفرالشيخ"), ("CO000306", "كفرالشيخ"), ("CO000312", "كفرالشيخ"),
    ("CO000295", "القليوبية"), ("CO000309", "كفرالشيخ"), ("CO000299", "المنوفية"),
    ("CO000308", "كفرالشيخ"), ("CO000297", "المنوفية"), ("CO000294", "القليوبية"),
    ("CO000304", "المنوفية"), ("CO000301", "المنوفية"), ("CO000300", "المنوفية"),
    ("CO000307", "كفرالشيخ"), ("CO000317", "الأسماعيلية"), ("CO000318", "الأسماعيلية"),
    ("CO000313", "كفرالشيخ"), ("CO000296", "المنوفية"), ("CO000316", "الأسماعيلية"),
    ("CO000303", "المنوفية"), ("CO000302", "المنوفية"), ("CO000026", "البحيرة"),
    ("CO000314", "المنيا"), ("CO000319", "بورسعيد"),
]


def ensure_dirs() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    (BASE / "data").mkdir(parents=True, exist_ok=True)


@contextmanager
def conn():
    """Short-lived SQLite connection with commit/rollback and close."""
    c = open_sqlite(DB_PATH, timeout_seconds=10)
    try:
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def db_write_with_retry(action, attempts: int = 6):
    """Reopen and retry a short write transaction when SQLite is locked/busy."""
    for attempt in range(attempts):
        try:
            with conn() as c:
                return action(c)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or attempt == attempts - 1:
                raise
            time.sleep(min(0.3 * (attempt + 1), 2))


def enable_wal() -> None:
    with sqlite3.connect(str(DB_PATH), timeout=15) as c:
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")


def seed_extra_mills(c) -> None:
    for term, region in EXTRA_MILLS:
        c.execute(
            "INSERT OR IGNORE INTO mills_profile(terminal_id,mill_name,region) VALUES(?,?,?)",
            (term, "مجهول - " + region, region),
        )


def init_db() -> None:
    from smart.infrastructure.db.mill_merchant_link_repo import ensure_fk_columns

    ensure_dirs()
    enable_wal()
    with conn() as c:
        c.executescript(MILLS_SCHEMA)
        ensure_fk_columns(c)
        c.execute(
            "UPDATE import_jobs SET status='interrupted', "
            "error_message='توقفت المهمة نتيجة إغلاق البرنامج. يرجى إعادة رفع الملف' "
            "WHERE status IN ('running','queued')"
        )
        seed_extra_mills(c)
        c.execute("INSERT OR IGNORE INTO mills_settings(key,value) VALUES('duplicate_window','day')")
