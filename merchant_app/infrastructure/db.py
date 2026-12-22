import os
import sqlite3
import sys
from pathlib import Path
from flask import g

BASE_PATH = Path(__file__).resolve().parents[1]
ROOT_PATH = BASE_PATH.parent
DB_PATH = Path(os.environ.get("MILLS_DB") or (ROOT_PATH / "smart.db"))
UPLOAD_DIR = Path(os.environ.get("MERCHANT_UPLOAD_DIR") or (ROOT_PATH / "merchant_uploads"))
LEGACY_DB = ROOT_PATH / "merchant_import" / "merchant.db"

sys.path.insert(0, str(ROOT_PATH))
import migrations  # noqa: E402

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
        g.db = sqlite3.connect(str(DB_PATH), timeout=30)
        g.db.row_factory = sqlite3.Row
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
    ensure_dirs()
    migrations.ensure(DB_PATH)
    import_legacy()
