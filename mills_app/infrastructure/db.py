import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("MILLS_DB", str(BASE.parent / "smart.db")))

sys.path.insert(0, str(BASE.parent))
import migrations  # noqa: E402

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
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=10000")
        c.execute("PRAGMA foreign_keys=ON")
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
    ensure_dirs()
    enable_wal()
    migrations.ensure(DB_PATH)
    with conn() as c:
        c.execute(
            "UPDATE import_jobs SET status='interrupted', "
            "error_message='توقفت المهمة نتيجة إغلاق البرنامج. يرجى إعادة رفع الملف' "
            "WHERE status IN ('running','queued')"
        )
        seed_extra_mills(c)
        c.execute("INSERT OR IGNORE INTO mills_settings(key,value) VALUES('duplicate_window','day')")
