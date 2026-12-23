"""Lightweight numbered SQL migration runner with SHA-256 checksum tracking."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from smart.infrastructure.db.sqlite_uow import open_sqlite


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations(
               version TEXT PRIMARY KEY,
               filename TEXT NOT NULL,
               checksum TEXT NOT NULL,
               applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
           )"""
    )


def apply_migrations(db_path: Path | str, migrations_dir: Path | str) -> list[str]:
    """Apply pending `NNNN_*.sql` migrations in ascending filename order.

    Returns the list of newly applied version strings.
    """
    folder = Path(migrations_dir)
    if not folder.is_dir():
        return []

    sql_files = sorted(folder.glob("*.sql"))
    applied_now: list[str] = []
    conn = open_sqlite(db_path, timeout_seconds=30)
    try:
        _ensure_migrations_table(conn)
        existing = {
            r["version"]: r["checksum"]
            for r in conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
        }
        for sql_file in sql_files:
            version = sql_file.stem.split("_", 1)[0]
            content = sql_file.read_text(encoding="utf-8")
            checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if version in existing:
                if existing[version] != checksum:
                    raise RuntimeError(
                        f"Migration {sql_file.name} checksum mismatch (already applied with different content)."
                    )
                continue
            conn.executescript(content)
            conn.execute(
                "INSERT INTO schema_migrations(version, filename, checksum) VALUES(?, ?, ?)",
                (version, sql_file.name, checksum),
            )
            conn.commit()
            applied_now.append(version)
        return applied_now
    finally:
        conn.close()
