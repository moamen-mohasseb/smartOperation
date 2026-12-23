from __future__ import annotations

import sqlite3
from pathlib import Path

from smart.bootstrap import build_container
from smart.domain.auth.entities import Actor
from smart.infrastructure.db.sqlite_uow import open_sqlite
from smart.infrastructure.storage.sqlite_backup import cleanup_backup_dir, create_verified_backup


def _init_minimal_schema(db_path: Path) -> None:
    conn = open_sqlite(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE employees(id INTEGER PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE cash_months(id INTEGER PRIMARY KEY, year INTEGER NOT NULL, month INTEGER NOT NULL, opening REAL NOT NULL DEFAULT 0);
            CREATE TABLE cash_entries(
                id INTEGER PRIMARY KEY, month_id INTEGER NOT NULL REFERENCES cash_months(id),
                entry_date TEXT NOT NULL, voucher TEXT DEFAULT '', description TEXT NOT NULL,
                category TEXT DEFAULT '', payee TEXT DEFAULT '', warning TEXT DEFAULT '',
                cash_in REAL NOT NULL DEFAULT 0, cash_out REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE staff_advances(
                id INTEGER PRIMARY KEY, employee_id INTEGER NOT NULL REFERENCES employees(id),
                amount_cents INTEGER NOT NULL, paid_date TEXT NOT NULL,
                cash_entry_id INTEGER REFERENCES cash_entries(id)
            );
            CREATE TABLE staff_spending(
                id INTEGER PRIMARY KEY, advance_id INTEGER NOT NULL REFERENCES staff_advances(id),
                spend_date TEXT NOT NULL, payee TEXT NOT NULL, category TEXT NOT NULL,
                description TEXT NOT NULL, invoice TEXT DEFAULT '',
                amount_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE TABLE advance_returns(
                id INTEGER PRIMARY KEY, advance_id INTEGER NOT NULL REFERENCES staff_advances(id),
                amount_cents INTEGER NOT NULL, return_date TEXT NOT NULL
            );
            CREATE TABLE custody_settlements(
                id INTEGER PRIMARY KEY, settle_date TEXT NOT NULL, cash_entry_id INTEGER,
                label_year INTEGER NOT NULL, label_month INTEGER NOT NULL,
                note TEXT DEFAULT '', created_by TEXT DEFAULT '',
                period_start TEXT, opening REAL, cash_in REAL, manager_out REAL,
                custody_out REAL, closing REAL
            );
            CREATE UNIQUE INDEX idx_custody_settlements_date ON custody_settlements(settle_date);
            CREATE UNIQUE INDEX idx_custody_settlements_label ON custody_settlements(label_year, label_month);
            CREATE TABLE cash_period_base(
                id INTEGER PRIMARY KEY CHECK(id=1), start_date TEXT NOT NULL,
                opening REAL NOT NULL, first_month_id INTEGER NOT NULL, note TEXT DEFAULT ''
            );
            CREATE TABLE reserve_settings(
                id INTEGER PRIMARY KEY CHECK(id=1), opening_cents INTEGER NOT NULL DEFAULT 0, opening_date TEXT NOT NULL
            );
            CREATE TABLE reserve_entries(
                id INTEGER PRIMARY KEY, date TEXT NOT NULL, description TEXT NOT NULL,
                category TEXT DEFAULT '', counterparty TEXT DEFAULT '', voucher TEXT DEFAULT '',
                received_cents INTEGER NOT NULL DEFAULT 0, paid_cents INTEGER NOT NULL DEFAULT 0,
                note TEXT DEFAULT ''
            );
            """
        )
        conn.execute("INSERT INTO employees(id, name) VALUES(1, 'صباح مسعود')")
        conn.execute("INSERT INTO cash_months(id, year, month, opening) VALUES(1, 2026, 11, 1000.0)")
        conn.execute(
            "INSERT INTO cash_entries(id, month_id, entry_date, description, category, cash_in, cash_out) "
            "VALUES(1, 1, '2026-11-01', 'وارد', 'وارد نقدي', 500.0, 0.0)"
        )
        conn.execute(
            "INSERT INTO cash_period_base(id, start_date, opening, first_month_id, note) "
            "VALUES(1, '2026-10-25', 1000.0, 1, 'init')"
        )
        conn.commit()
    finally:
        conn.close()


def test_open_sqlite_enforces_foreign_keys(tmp_path: Path):
    db_path = tmp_path / "test.db"
    _init_minimal_schema(db_path)
    conn = open_sqlite(db_path)
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_reserve_summary_reads_live_settlement_balance(tmp_path: Path):
    db_path = tmp_path / "test.db"
    _init_minimal_schema(db_path)
    container = build_container(db_path)
    mgr = Actor(username="manager", role="manager")
    container.set_reserve_opening.execute(mgr, "200.00", "2026-11-01")
    container.add_reserve_entry.execute(
        mgr,
        raw_date="2026-11-02",
        description="إيداع",
        raw_received="50.00",
        raw_paid="0",
    )
    summary = container.get_reserve_summary.execute(mgr)
    assert summary.balance_cents == 25000
    assert summary.main_balance_cents == 150000  # 1000 opening + 500 cash_in


def test_verified_backup_creates_and_cleans_up(tmp_path: Path):
    db_path = tmp_path / "test.db"
    _init_minimal_schema(db_path)
    temp_dir, backup_file = create_verified_backup(db_path, pages=50, sleep=0.0)
    try:
        assert backup_file.is_file()
        c = sqlite3.connect(str(backup_file))
        try:
            assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert c.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 1
        finally:
            c.close()
    finally:
        cleanup_backup_dir(temp_dir)
    assert not temp_dir.exists()
