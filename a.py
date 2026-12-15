import sqlite3
from settlements import refresh_snapshots

DB_PATH = "smart.db"  # عدّل المسار إذا كان مختلفًا
with sqlite3.connect(DB_PATH) as c:
    c.row_factory = sqlite3.Row
    refresh_snapshots(c, only_missing=False, from_date=None)
    c.commit()