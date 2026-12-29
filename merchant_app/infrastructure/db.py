import os
import sqlite3
from pathlib import Path
from flask import g

from smart.infrastructure.db.sqlite_uow import open_sqlite

BASE_PATH = Path(__file__).resolve().parents[1]
ROOT_PATH = BASE_PATH.parent
DB_PATH = Path(os.environ.get("MILLS_DB") or (ROOT_PATH / "smart.db"))
UPLOAD_DIR = Path(os.environ.get("MERCHANT_UPLOAD_DIR") or (ROOT_PATH / "merchant_uploads"))
LEGACY_DB = ROOT_PATH / "merchant_import" / "merchant.db"

MERCHANT_SCHEMA = """
CREATE TABLE IF NOT EXISTS mch_batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, filename TEXT, uploaded_at TEXT,
  rows_total INTEGER DEFAULT 0, rows_new INTEGER DEFAULT 0, rows_updated INTEGER DEFAULT 0,
  rows_skipped INTEGER DEFAULT 0, details TEXT);
CREATE TABLE IF NOT EXISTS mch_merchants(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  governorate TEXT, name_ar TEXT, name_en TEXT, manager TEXT, activity TEXT, service TEXT,
  replacement_code TEXT, machine_code TEXT, address TEXT, machine_type TEXT, machine_serial TEXT,
  phone TEXT, commercial_reg TEXT, tax_card TEXT, license TEXT, national_id TEXT, email TEXT,
  iban TEXT, bank TEXT, contract_date TEXT, guarantor_code TEXT, mid_card TEXT,
  contract_status TEXT, notes TEXT, mcc TEXT, rate TEXT,
  rejected INTEGER DEFAULT 0, reject_reason TEXT, rejected_at TEXT,
  has_request INTEGER DEFAULT 0, has_response INTEGER DEFAULT 0,
  request_batch_id INTEGER, response_batch_id INTEGER,
  raw_request TEXT, raw_response TEXT, created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS mch_ix_m_nid ON mch_merchants(national_id);
CREATE TABLE IF NOT EXISTS mch_merchant_keys(
  id INTEGER PRIMARY KEY AUTOINCREMENT, merchant_id INTEGER, key_type TEXT,
  tid TEXT, mid TEXT, batch_id INTEGER, created_at TEXT);
CREATE INDEX IF NOT EXISTS mch_ix_k_m ON mch_merchant_keys(merchant_id);
CREATE INDEX IF NOT EXISTS mch_ix_k_tid ON mch_merchant_keys(tid);
CREATE TABLE IF NOT EXISTS mch_transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, op_type TEXT, service_type TEXT,
  mask_pan TEXT, msgtype TEXT, acceptor_name TEXT, amount REAL, refnum TEXT, respcode TEXT,
  trandate TEXT, entityid TEXT, termid TEXT, local_time TEXT, local_date TEXT, address1 TEXT,
  merchant_id INTEGER, gov TEXT,
  UNIQUE(refnum, termid, local_date, amount));
CREATE INDEX IF NOT EXISTS mch_ix_t_m ON mch_transactions(merchant_id);
CREATE INDEX IF NOT EXISTS mch_ix_t_term ON mch_transactions(termid);
CREATE INDEX IF NOT EXISTS mch_ix_t_ent ON mch_transactions(entityid);
CREATE INDEX IF NOT EXISTS mch_ix_t_date ON mch_transactions(local_date);
CREATE INDEX IF NOT EXISTS mch_ix_t_type ON mch_transactions(op_type);
CREATE TABLE IF NOT EXISTS mch_edit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, merchant_id INTEGER, field TEXT,
  old_value TEXT, new_value TEXT, changed_by TEXT, changed_at TEXT);
CREATE INDEX IF NOT EXISTS mch_ix_edit_m ON mch_edit_log(merchant_id);
CREATE TABLE IF NOT EXISTS mill_merchant_links(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  terminal_id TEXT NOT NULL,
  merchant_id INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(terminal_id, merchant_id));
CREATE INDEX IF NOT EXISTS ix_mml_terminal ON mill_merchant_links(terminal_id);
CREATE INDEX IF NOT EXISTS ix_mml_merchant ON mill_merchant_links(merchant_id);
"""

LEGACY_TABLES = (
    ("batches", "mch_batches"),
    ("merchants", "mch_merchants"),
    ("merchant_keys", "mch_merchant_keys"),
    ("transactions", "mch_transactions"),
)


def ensure_dirs() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def get_db():
    if "db" not in g:
        g.db = open_sqlite(DB_PATH, timeout_seconds=30)
    return g.db


def close_db(_) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def import_legacy() -> None:
    """One-time merge of legacy merchant.db into smart.db when merchant tables are empty."""
    if not LEGACY_DB.is_file():
        return
    c = sqlite3.connect(str(DB_PATH), timeout=60)
    done = False
    try:
        if any(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for _, t in LEGACY_TABLES):
            return
        c.execute("ATTACH DATABASE ? AS old", (str(LEGACY_DB),))
        for old_t, new_t in LEGACY_TABLES:
            old_cols = [r[1] for r in c.execute(f"PRAGMA old.table_info({old_t})")]
            new_cols = [r[1] for r in c.execute(f"PRAGMA main.table_info({new_t})")]
            cols = ",".join(x for x in old_cols if x in new_cols)
            if cols:
                c.execute(f"INSERT OR IGNORE INTO main.{new_t}({cols}) SELECT {cols} FROM old.{old_t}")
        c.commit()
        c.execute("DETACH DATABASE old")
        done = True
    except Exception as e:
        c.rollback()
        print("merchant import failed:", type(e).__name__, e, flush=True)
    finally:
        c.close()
    if done:
        try:
            os.replace(LEGACY_DB, str(LEGACY_DB) + ".imported")
        except OSError:
            pass


def init_db() -> None:
    from smart.infrastructure.db.mill_merchant_link_repo import ensure_fk_columns

    ensure_dirs()
    c = open_sqlite(DB_PATH, timeout_seconds=30)
    try:
        c.executescript(MERCHANT_SCHEMA)
        ensure_fk_columns(c)
        c.commit()
    finally:
        c.close()
    import_legacy()
