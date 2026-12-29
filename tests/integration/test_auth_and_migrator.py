from __future__ import annotations

from pathlib import Path

import pytest

from smart.infrastructure.db.auth_repo import SQLiteAuthRepo, ensure_auth_schema
from smart.infrastructure.db.migrator import apply_migrations
from smart.infrastructure.db.sqlite_uow import open_sqlite


def test_auth_repo_snapshot_and_login_accounts(tmp_path: Path):
    db_path = tmp_path / "auth.db"
    conn = open_sqlite(db_path)
    try:
        ensure_auth_schema(conn)
        conn.execute("INSERT INTO app_users VALUES('manager', 'manager', 'hash1')")
        conn.execute("INSERT INTO app_users VALUES('staff', 'staff', 'hash2')")
        conn.execute("INSERT INTO app_users VALUES('ali', 'mills_manager', 'hash3')")
        repo = SQLiteAuthRepo(conn)
        repo.save_perms("ali", "cash_view,no_mills")
        conn.commit()

        assert repo.has_users() is True
        snap = repo.load_auth_snapshot("ali", "mills_manager")
        assert snap["account"]["role"] == "mills_manager"
        assert snap["perms"] == {"cash_view"}
        assert snap["disabled"] is False

        assert [u for u, _ in repo.list_login_accounts()] == ["manager", "staff", "ali"]

        repo.save_perms("ali", "cash_view,no_mills,disabled")
        assert repo.load_auth_snapshot("ali", "mills_manager")["disabled"] is True
        assert [u for u, _ in repo.list_login_accounts()] == ["manager", "staff"]
    finally:
        conn.close()


def test_migrator_applies_idempotently_and_detects_checksum_drift(tmp_path: Path):
    db_path = tmp_path / "mig.db"
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    m1 = mig_dir / "0001_init.sql"
    m1.write_text("CREATE TABLE sample_items(id INTEGER PRIMARY KEY, name TEXT);", encoding="utf-8")

    assert apply_migrations(db_path, mig_dir) == ["0001"]
    assert apply_migrations(db_path, mig_dir) == []

    # Checksum drift must fail loudly
    m1.write_text("CREATE TABLE sample_items(id INTEGER PRIMARY KEY, name TEXT, extra TEXT);", encoding="utf-8")
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        apply_migrations(db_path, mig_dir)


def test_real_baseline_migration_is_idempotent(tmp_path: Path):
    root = Path(__file__).resolve().parents[2]
    db_path = tmp_path / "baseline.db"
    assert apply_migrations(db_path, root / "migrations") == ["0001", "0002"]
    assert apply_migrations(db_path, root / "migrations") == []
