"""Safe online SQLite backup without loading the entire database into RAM."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path


def create_verified_backup(db_path: Path | str, *, pages: int = 1000, sleep: float = 0.05) -> tuple[Path, Path]:
    """Create a consistent SQLite backup in a temporary directory.

    Returns `(temp_dir, backup_file)`. Caller is responsible for removing `temp_dir`
    after streaming the file (e.g. via `response.call_on_close`).
    """
    src_path = Path(db_path).resolve()
    temp_dir = Path(tempfile.mkdtemp(prefix="smart_backup_"))
    target = temp_dir / "smart.db"
    try:
        source = sqlite3.connect(f"file:{src_path.as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            dest = sqlite3.connect(str(target))
            try:
                source.backup(dest, pages=pages, sleep=sleep)
            finally:
                dest.close()
        finally:
            source.close()

        check = sqlite3.connect(str(target))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise RuntimeError("SQLite backup failed integrity check")
        finally:
            check.close()
        return temp_dir, target
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def cleanup_backup_dir(temp_dir: Path) -> None:
    shutil.rmtree(temp_dir, ignore_errors=True)
