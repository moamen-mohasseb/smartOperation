from __future__ import annotations

import sys
import types
from pathlib import Path

from mills_app.infrastructure.repositories.mills_repository import psp_mill_payments
from smart.infrastructure.db.mill_merchant_link_repo import (
    link_mill_merchant,
    links_by_merchant,
    links_by_terminal,
    list_all_merchants,
    list_all_mills,
    merchants_for_terminal,
    mills_for_merchant,
    unlink_mill_merchant,
)
from smart.infrastructure.db.migrator import apply_migrations
from smart.infrastructure.db.sqlite_uow import open_sqlite


def _ensure_openpyxl_stub() -> None:
    if "openpyxl" not in sys.modules:
        ox = types.ModuleType("openpyxl")
        ox.Workbook = object
        sys.modules["openpyxl"] = ox
        for sub in ("openpyxl.styles", "openpyxl.utils"):
            m = types.ModuleType(sub)
            m.Font = m.PatternFill = m.Alignment = object
            m.get_column_letter = lambda i: "A"
            sys.modules[sub] = m


def _create_shared_schema(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE mills_profile(
            terminal_id TEXT PRIMARY KEY,
            mill_name TEXT NOT NULL,
            region TEXT DEFAULT '',
            status TEXT DEFAULT 'نشط'
        );
        CREATE TABLE mill_transactions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            terminal_id TEXT NOT NULL,
            transaction_day TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            transaction_status TEXT NOT NULL
        );
        CREATE TABLE mch_merchants(
            id INTEGER PRIMARY KEY,
            name_ar TEXT,
            name_en TEXT,
            governorate TEXT
        );
        CREATE TABLE mch_transactions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER,
            op_type TEXT,
            acceptor_name TEXT,
            termid TEXT,
            gov TEXT,
            local_date TEXT,
            amount REAL
        );
        """
    )


def test_link_repo_handles_missing_tables_without_writing(tmp_path: Path):
    conn = open_sqlite(tmp_path / "empty.db")
    try:
        assert mills_for_merchant(conn, 1) == []
        assert merchants_for_terminal(conn, "CO000001") == []
        assert links_by_terminal(conn, ["CO000001"]) == {}
        assert links_by_merchant(conn, [1]) == {}
        assert list_all_mills(conn) == []
        assert list_all_merchants(conn) == []
        assert unlink_mill_merchant(conn, "CO000001", 1) == 0
        # Confirm no table was created by read/unlink helpers
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "mill_merchant_links" not in tables
    finally:
        conn.close()


def test_manual_link_with_nothing_in_common_appears_on_both_sides(tmp_path: Path):
    _ensure_openpyxl_stub()
    from merchant_app.presentation.routes.dashboard import query_mill_payments

    db_path = tmp_path / "linked.db"
    conn = open_sqlite(db_path)
    try:
        _create_shared_schema(conn)
        conn.executescript(
            """
            -- Mill in Luxor, Merchant in Cairo with zero shared words/IDs/regions
            INSERT INTO mills_profile VALUES ('CO999001', 'الأمل للطحين', 'الأقصر', 'نشط');
            INSERT INTO mills_profile VALUES ('CO999002', 'الوفاء', 'القاهرة', 'نشط');
            INSERT INTO mill_transactions(terminal_id, transaction_day, amount_cents, transaction_status) VALUES
                ('CO999001', '2026-12-05', 250000, 'Success'),
                ('CO999001', '2026-12-06', 50000, 'Failed'),
                ('CO999001', '2026-11-05', 100000, 'Success');

            INSERT INTO mch_merchants VALUES
                (10, 'سوبر ماركت النور', 'El Nour Market', 'القاهرة'),
                (11, 'بقالة الأصدقاء', 'Friends Grocery', 'أسوان'),
                (12, 'مطحن النيل', 'Nile Mill', 'الأقصر');
            INSERT INTO mch_transactions(merchant_id, op_type, acceptor_name, termid, gov, local_date, amount) VALUES
                (10, 'PSP', 'EL NOUR', 'SM777', 'القاهرة', '2026-12-10', 1500.25),
                (10, 'CICO', 'EL NOUR', 'H777', 'القاهرة', '2026-12-11', 200.75),
                (12, 'PSP', 'NILE MILL', 'SM888', 'الأقصر', '2026-12-12', 400.00);
            """
        )

        # Link unrelated merchant #10 (Cairo, no mill keyword) <-> mill CO999001 (Luxor)
        assert link_mill_merchant(conn, "co999001", 10, note="manual owner match", created_by="admin") is True
        # Duplicate link is idempotent
        assert link_mill_merchant(conn, "CO999001", 10, note="duplicate", created_by="admin") is False
        # Also link merchant #11 (0 transactions, Aswan, no mill keyword) <-> mill CO999001 (Luxor)
        assert link_mill_merchant(conn, "CO999001", 11, note="zero tx linked", created_by="admin") is True
        # Also link keyword merchant #12 <-> CO999001 (must not double-count!)
        assert link_mill_merchant(conn, "CO999001", 12, note="already keyword mill", created_by="admin") is True
        conn.commit()

        # Verify sorting puts preferred governorate first while still listing ALL options
        sorted_mills = list_all_mills(conn, prefer_gov="القاهرة")
        assert sorted_mills[0]["terminal_id"] == "CO999001" or sorted_mills[0]["region"] == "القاهرة"
        assert sorted_mills[0]["region"] == "القاهرة"
        assert len(sorted_mills) == 2

        sorted_merchants = list_all_merchants(conn, prefer_region="الأقصر")
        assert sorted_merchants[0]["id"] == 12
        assert len(sorted_merchants) == 3

        # Merchant side -> sees linked mill's successful period transactions
        m10_mills = mills_for_merchant(conn, 10, "2026-12-01", "2026-12-31")
        assert len(m10_mills) == 1
        assert m10_mills[0]["terminal_id"] == "CO999001"
        assert m10_mills[0]["tx_count"] == 1
        assert m10_mills[0]["sales_cents"] == 250000
        assert m10_mills[0]["note"] == "manual owner match"

        # Mills side -> sees linked merchants for CO999001
        t_links = merchants_for_terminal(conn, "CO999001")
        assert {x["merchant_id"] for x in t_links} == {10, 11, 12}

        # Mills dashboard PSP block for Luxor includes #10 (Cairo tx), #11 (0 tx!), and #12 (keyword match)
        psp_rows, psp_summary = psp_mill_payments(conn, "2026-12-01", "2026-12-31", "الأقصر")
        by_mid = {r["merchant_id"]: r for r in psp_rows}
        assert set(by_mid.keys()) == {10, 11, 12}
        assert by_mid[10]["total_amount"] == 1500.25
        assert by_mid[10]["linked_terminals"] == "CO999001"
        assert by_mid[10]["is_manual_link"] is True
        assert by_mid[11]["tx_count"] == 0
        assert by_mid[11]["total_amount"] == 0.0
        assert by_mid[11]["linked_terminals"] == "CO999001"
        assert by_mid[12]["total_amount"] == 400.00  # Not double-counted!
        assert psp_summary == {"count": 3, "tx_count": 2, "total_amount": 1900.25}

        # Merchant dashboard block for Luxor includes #10 (Cairo tx), #11 (Aswan 0 tx), and #12 (keyword match)
        m_rows, m_summary = query_mill_payments(conn, "2026-12-01", "2026-12-31", "الأقصر")
        m_by_id = {r["merchant_id"]: r for r in m_rows}
        assert set(m_by_id.keys()) == {10, 11, 12}
        assert m_by_id[10]["total_amount"] == 1701.00  # PSP + CICO
        assert m_by_id[10]["linked_terminals"] == "CO999001"
        assert m_by_id[11]["tx_count"] == 0
        assert m_by_id[11]["total_amount"] == 0.0
        assert m_by_id[12]["total_amount"] == 400.00
        assert m_summary == {"count": 3, "tx_count": 3, "total_amount": 2101.00}

        # Merchant dashboard block for Cairo STILL includes #10 (matches merchant's own governorate)
        c_rows, _ = query_mill_payments(conn, "2026-12-01", "2026-12-31", "القاهرة")
        assert [r["merchant_id"] for r in c_rows] == [10]

        # Unlink merchant #10 -> immediately disappears from Luxor views
        assert unlink_mill_merchant(conn, "CO999001", 10) == 1
        assert unlink_mill_merchant(conn, "CO999001", 10) == 0
        conn.commit()
        assert mills_for_merchant(conn, 10) == []
        psp_after, _ = psp_mill_payments(conn, "2026-12-01", "2026-12-31", "الأقصر")
        assert {r["merchant_id"] for r in psp_after} == {11, 12}
    finally:
        conn.close()


def test_migration_0002_applies_cleanly(tmp_path: Path):
    db_path = tmp_path / "mig.db"
    mig_dir = Path(__file__).resolve().parents[2] / "migrations"
    applied = apply_migrations(db_path, mig_dir)
    assert "0002" in applied
    conn = open_sqlite(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "mill_merchant_links" in tables
    finally:
        conn.close()
    # Re-applying is a no-op
    assert apply_migrations(db_path, mig_dir) == []


def test_direct_fk_columns_sync_and_bidirectional_lookup(tmp_path: Path):
    import sqlite3
    import pytest
    from smart.infrastructure.db.mill_merchant_link_repo import ensure_fk_columns

    _ensure_openpyxl_stub()
    from merchant_app.presentation.routes.dashboard import query_mill_payments

    db_path = tmp_path / "fk.db"
    conn = open_sqlite(db_path)
    try:
        _create_shared_schema(conn)
        conn.executescript(
            """
            INSERT INTO mills_profile VALUES ('CO100001', 'مطحن أ', 'الأقصر', 'نشط');
            INSERT INTO mills_profile VALUES ('CO100002', 'مطحن ب', 'أسوان', 'نشط');
            INSERT INTO mch_merchants VALUES (1, 'محل النجاح', 'Nagah Shop', 'القاهرة');
            INSERT INTO mch_merchants VALUES (2, 'سوق السلام', 'Salam Souq', 'الإسكندرية');
            INSERT INTO mch_transactions(merchant_id, op_type, acceptor_name, termid, gov, local_date, amount) VALUES
                (1, 'PSP', 'NAGAH', 'SM1', 'القاهرة', '2026-12-10', 300.0),
                (2, 'PSP', 'SALAM', 'SM2', 'الإسكندرية', '2026-12-11', 450.0);
            """
        )

        # Idempotent ALTER TABLE adds both FK columns
        ensure_fk_columns(conn)
        ensure_fk_columns(conn)
        m_cols = {r[1] for r in conn.execute("PRAGMA table_info(mills_profile)")}
        c_cols = {r[1] for r in conn.execute("PRAGMA table_info(mch_merchants)")}
        assert "merchant_id" in m_cols
        assert "mill_terminal_id" in c_cols

        # Invalid FK value is rejected by SQLite foreign_keys=ON
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mch_merchants SET mill_terminal_id='DOES_NOT_EXIST' WHERE id=1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mills_profile SET merchant_id=9999 WHERE terminal_id='CO100001'")

        # Linking via repo populates BOTH FK columns
        assert link_mill_merchant(conn, "CO100001", 1, note="primary") is True
        conn.commit()
        assert conn.execute("SELECT merchant_id FROM mills_profile WHERE terminal_id='CO100001'").fetchone()[0] == 1
        assert conn.execute("SELECT mill_terminal_id FROM mch_merchants WHERE id=1").fetchone()[0] == "CO100001"

        # Linking a second mill updates merchant FK; unlinking it falls back to CO100001
        assert link_mill_merchant(conn, "CO100002", 1, note="secondary") is True
        assert conn.execute("SELECT mill_terminal_id FROM mch_merchants WHERE id=1").fetchone()[0] == "CO100002"
        assert unlink_mill_merchant(conn, "CO100002", 1) == 1
        assert conn.execute("SELECT mill_terminal_id FROM mch_merchants WHERE id=1").fetchone()[0] == "CO100001"
        assert conn.execute("SELECT merchant_id FROM mills_profile WHERE terminal_id='CO100002'").fetchone()[0] is None

        # Unlinking the last link clears both FK columns to NULL
        assert unlink_mill_merchant(conn, "CO100001", 1) == 1
        assert conn.execute("SELECT merchant_id FROM mills_profile WHERE terminal_id='CO100001'").fetchone()[0] is None
        assert conn.execute("SELECT mill_terminal_id FROM mch_merchants WHERE id=1").fetchone()[0] is None

        # Direct SQL UPDATE to FK column alone (no row in mill_merchant_links) works on BOTH apps!
        conn.execute("UPDATE mch_merchants SET mill_terminal_id='CO100002' WHERE id=2")
        conn.commit()
        assert [x["terminal_id"] for x in mills_for_merchant(conn, 2)] == ["CO100002"]
        assert [x["merchant_id"] for x in merchants_for_terminal(conn, "CO100002")] == [2]
        psp_rows, _ = psp_mill_payments(conn, "2026-12-01", "2026-12-31", "أسوان")
        assert [r["merchant_id"] for r in psp_rows] == [2]
        m_rows, _ = query_mill_payments(conn, "2026-12-01", "2026-12-31", "أسوان")
        assert [r["merchant_id"] for r in m_rows] == [2]
        assert m_rows[0]["linked_terminals"] == "CO100002"
    finally:
        conn.close()
