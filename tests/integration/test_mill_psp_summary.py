from __future__ import annotations

from pathlib import Path

from mills_app.infrastructure.repositories.mills_repository import psp_mill_payments
from smart.infrastructure.db.sqlite_uow import open_sqlite


def test_psp_mill_payments_filters_psp_and_normalizes_gov(tmp_path: Path):
    db_path = tmp_path / "mills_psp.db"
    conn = open_sqlite(db_path)
    try:
        # Gracefully returns empty when merchant tables are absent
        assert psp_mill_payments(conn, "2026-12-01", "2026-12-31", "الأقصر") == (
            [],
            {"count": 0, "tx_count": 0, "total_amount": 0.0},
        )

        conn.executescript(
            """
            CREATE TABLE mch_merchants(id INTEGER PRIMARY KEY, name_ar TEXT, name_en TEXT, governorate TEXT);
            CREATE TABLE mch_transactions(
                id INTEGER PRIMARY KEY, merchant_id INTEGER, op_type TEXT,
                acceptor_name TEXT, termid TEXT, gov TEXT, local_date TEXT, amount REAL
            );
            INSERT INTO mch_merchants VALUES
                (1, 'مطحن النيل', 'Nile Flour', 'أسيوط'),
                (2, 'بقالة السلام', 'Salam Shop', 'أسيوط');
            INSERT INTO mch_transactions VALUES
                (1, 1, 'PSP', 'NILE', 'SM10', 'أسيوط', '2026-12-05', 1200.50),
                (2, 1, 'CICO', 'NILE', 'H10', 'أسيوط', '2026-12-06', 999.00),
                (3, 2, 'PSP', 'SALAM', 'SM20', 'أسيوط', '2026-12-06', 500.00),
                (4, NULL, 'PSP', 'Delta Mill POS', 'SM30', 'كفر الشيخ', '2026-12-10', 800.00),
                (5, 1, 'PSP', 'NILE', 'SM10', 'أسيوط', '2026-11-10', 400.00);
            """
        )

        # Normalized region match ('اسيوط' matches 'أسيوط'), PSP only, current month only
        rows, summary = psp_mill_payments(conn, "2026-12-01", "2026-12-31", "اسيوط")
        assert len(rows) == 1
        assert rows[0]["name"] == "مطحن النيل"
        assert rows[0]["tx_count"] == 1
        assert rows[0]["total_amount"] == 1200.5
        assert summary == {"count": 1, "tx_count": 1, "total_amount": 1200.5}

        # National view ('الكل') includes unlinked 'Delta Mill POS'
        rows_all, summary_all = psp_mill_payments(conn, "2026-12-01", "2026-12-31", "الكل")
        assert [r["name"] for r in rows_all] == ["مطحن النيل", "Delta Mill POS"]
        assert summary_all == {"count": 2, "tx_count": 2, "total_amount": 2000.5}
    finally:
        conn.close()


def test_merchant_query_mill_payments_includes_zero_tx_mills_in_gov(tmp_path: Path):
    import sys
    import types

    if "openpyxl" not in sys.modules:
        ox = types.ModuleType("openpyxl")
        ox.Workbook = object
        sys.modules["openpyxl"] = ox
        for sub in ("openpyxl.styles", "openpyxl.utils"):
            m = types.ModuleType(sub)
            m.Font = m.PatternFill = m.Alignment = object
            m.get_column_letter = lambda i: "A"
            sys.modules[sub] = m

    from merchant_app.presentation.routes.dashboard import query_mill_payments

    db_path = tmp_path / "mch_mills.db"
    conn = open_sqlite(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE mch_merchants(id INTEGER PRIMARY KEY, name_ar TEXT, name_en TEXT, governorate TEXT);
            CREATE TABLE mch_transactions(
                id INTEGER PRIMARY KEY, merchant_id INTEGER, op_type TEXT,
                acceptor_name TEXT, termid TEXT, gov TEXT, local_date TEXT, amount REAL
            );
            INSERT INTO mch_merchants VALUES
                (1, 'مطحن النيل', 'Nile Flour', 'أسيوط'),
                (2, 'مطحن الصعيد الحديث', '', 'اسيوط'),
                (3, 'مطحن آخر', 'Other Mill', 'الأقصر'),
                (4, 'بقالة السلام', 'Salam Shop', 'أسيوط');
            INSERT INTO mch_transactions VALUES
                (1, 1, 'PSP', 'NILE', 'SM10', 'أسيوط', '2026-12-05', 1200.50),
                (2, 1, 'CICO', 'NILE', 'H10', 'أسيوط', '2026-12-06', 300.25),
                (3, 1, 'PSP', 'NILE', 'SM10', 'أسيوط', '2026-11-05', 999.00),
                (4, NULL, 'PSP', 'Upper Mill POS', 'SM30', 'أسيوط', '2026-12-10', 500.00);
            """
        )

        # Chosen gov = 'أسيوط' in Dec 2026 -> includes merchant 1 (1500.75), merchant 2 (0 tx!), and unlinked Upper Mill POS (500.00)
        rows, summary = query_mill_payments(conn, "2026-12-01", "2026-12-31", "أسيوط")
        by_name = {r["name"]: r for r in rows}
        assert set(by_name.keys()) == {"مطحن النيل", "مطحن الصعيد الحديث", "Upper Mill POS"}
        assert by_name["مطحن النيل"]["tx_count"] == 2
        assert by_name["مطحن النيل"]["total_amount"] == 1500.75
        assert by_name["مطحن الصعيد الحديث"]["tx_count"] == 0
        assert by_name["مطحن الصعيد الحديث"]["total_amount"] == 0.0
        assert by_name["Upper Mill POS"]["total_amount"] == 500.0
        assert summary == {"count": 3, "tx_count": 3, "total_amount": 2000.75}
    finally:
        conn.close()


def test_both_dashboards_show_zero_tx_linked_mill_and_sales_block(tmp_path: Path):
    import sys
    import types
    from smart.infrastructure.db.mill_merchant_link_repo import link_mill_merchant

    if "openpyxl" not in sys.modules:
        ox = types.ModuleType("openpyxl")
        ox.__path__ = []
        ox.Workbook = object
        ox.load_workbook = lambda *a, **kw: None
        sys.modules["openpyxl"] = ox
        for sub in ("openpyxl.styles", "openpyxl.utils", "openpyxl.cell", "openpyxl.drawing", "openpyxl.drawing.image"):
            m = types.ModuleType(sub)
            m.__path__ = []
            m.Font = m.PatternFill = m.Alignment = m.Border = m.Side = m.Image = object
            m.get_column_letter = lambda i: "A"
            sys.modules[sub] = m

    from merchant_app.presentation.routes.dashboard import query_mill_sales, resolve_mill_sales_range

    conn = open_sqlite(tmp_path / "both_blocks.db")
    try:
        conn.executescript(
            """
            CREATE TABLE mills_profile(terminal_id TEXT PRIMARY KEY, mill_name TEXT, region TEXT, status TEXT);
            CREATE TABLE mill_transactions(terminal_id TEXT, transaction_day TEXT, amount_cents INTEGER, transaction_status TEXT);
            CREATE TABLE mch_merchants(id INTEGER PRIMARY KEY, name_ar TEXT, name_en TEXT, governorate TEXT);
            CREATE TABLE mch_merchant_keys(id INTEGER PRIMARY KEY, merchant_id INTEGER, key_type TEXT, tid TEXT);
            CREATE TABLE mch_transactions(id INTEGER PRIMARY KEY, merchant_id INTEGER, op_type TEXT, acceptor_name TEXT, termid TEXT, gov TEXT, local_date TEXT, amount REAL);
            INSERT INTO mills_profile VALUES ('CO000172', 'شركه مطاحن مصر العليا', 'الأقصر', 'نشط');
            INSERT INTO mill_transactions VALUES
                ('CO000172', '2026-12-07', 516476450, 'Success'),
                ('CO000172', '2026-11-25', 999999900, 'Success');
            INSERT INTO mch_merchants VALUES (65, 'مطحن سلندرات الأقصر - مطحن الاتحاد', '', 'الأقصر');
            INSERT INTO mch_merchant_keys VALUES (1, 65, 'PSP', 'SM000760');
            """
        )
        link_mill_merchant(conn, "CO000172", 65)
        conn.commit()

        # Mills PSP block STILL shows merchant #65 with SM000760 and 0.00 despite 0 PSP tx!
        psp_rows, psp_summary = psp_mill_payments(conn, "2026-12-01", "2026-12-07", "الأقصر")
        assert len(psp_rows) == 1
        assert psp_rows[0]["merchant_id"] == 65
        assert psp_rows[0]["termid"] == "SM000760"
        assert psp_rows[0]["linked_terminals"] == "CO000172"
        assert psp_rows[0]["tx_count"] == 0
        assert psp_rows[0]["total_amount"] == 0.0
        assert psp_summary == {"count": 1, "tx_count": 0, "total_amount": 0.0}

        # When no period filter is set, default to latest month (matches Mills dashboard, excludes Nov!)
        sd1, sd2 = resolve_mill_sales_range(conn, "", "", "الأقصر")
        assert (sd1, sd2) == ("2026-12-01", "2026-12-07")

        # Merchant dashboard sales block shows CO000172 with linked merchant #65 and 5,164,764.50!
        sales_rows, sales_summary = query_mill_sales(conn, sd1, sd2, "الأقصر")
        assert len(sales_rows) == 1
        assert sales_rows[0]["terminal_id"] == "CO000172"
        assert sales_rows[0]["sales_cents"] == 516476450
        assert sales_rows[0]["linked_merchants"][0]["merchant_id"] == 65
        assert sales_summary == {"operations": 1, "sales_cents": 516476450}
    finally:
        conn.close()
