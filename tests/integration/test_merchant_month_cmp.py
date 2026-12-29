from __future__ import annotations

import sys
import types
from pathlib import Path

from flask import Flask

from smart.infrastructure.db.sqlite_uow import open_sqlite


def _ensure_openpyxl_stub() -> None:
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


def test_merchant_month_comparison_same_period_and_full_month(tmp_path: Path):
    _ensure_openpyxl_stub()
    from merchant_app.presentation.routes.dashboard import query_month_comparison

    conn = open_sqlite(tmp_path / "mch_cmp.db")
    try:
        conn.executescript(
            """
            CREATE TABLE mch_transactions(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                merchant_id INTEGER,
                termid TEXT,
                op_type TEXT,
                gov TEXT,
                local_date TEXT,
                amount REAL
            );
            INSERT INTO mch_transactions(merchant_id, termid, op_type, gov, local_date, amount) VALUES
                -- Current month (2026-12, days 1..7)
                (1, 'SM1', 'PSP', 'الأقصر', '2026-12-03', 1000.0),
                (2, 'H1', 'CICO', 'الأقصر', '2026-12-07', 500.0),
                -- Other governorate (must be excluded when filtering الأقصر)
                (9, 'SM9', 'PSP', 'القاهرة', '2026-12-05', 9999.0),
                -- Previous month (2026-11): 1..7 has 1000.0; day 20 has 400.0 (full month = 1400.0)
                (1, 'SM1', 'PSP', 'الأقصر', '2026-11-05', 1000.0),
                (3, 'H3', 'CICO', 'الأقصر', '2026-11-20', 400.0);
            """
        )

        app = Flask(__name__)
        with app.test_request_context("/?to=2026-12-07"):
            rows, dday = query_month_comparison(conn, "2026-12-01", "2026-12-07", "الأقصر", n=3)

        assert dday == 7
        # Zero-payment month (2026-10) must be hidden
        assert [r["month"] for r in rows] == ["2026-12", "2026-11"]

        cur, nov = rows
        assert cur["start"] == "2026-12-01" and cur["end"] == "2026-12-07"
        assert cur["n"] == 2 and cur["cico"] == 1 and cur["psp"] == 1
        assert cur["amount"] == 1500.0
        assert cur["merchants"] == 2 and cur["terms"] == 2
        assert cur["pct"] is None and cur["full"] is None

        # Nov same-period (1..7): 1000.0 -> cur is +50.0% higher!
        assert nov["start"] == "2026-11-01" and nov["end"] == "2026-11-07"
        assert nov["amount"] == 1000.0
        assert nov["pct"] == 50.0
        assert nov["full"]["amount"] == 1400.0
        assert nov["full"]["merchants"] == 2
    finally:
        conn.close()


def test_mills_detect_best_sheet_and_hide_zero_months(tmp_path: Path):
    _ensure_openpyxl_stub()
    from mills_app.application.import_service import detect_best_sheet
    from mills_app.infrastructure.repositories.mills_repository import month_comparison

    class _Sheet:
        def __init__(self, rows):
            self._rows = rows

        def iter_rows(self, min_row=1, max_row=None, values_only=True):
            data = self._rows[min_row - 1:max_row]
            return iter(data)

    class _WB:
        def __init__(self, sheets: dict):
            self._sheets = {k: _Sheet(v) for k, v in sheets.items()}
            self.sheetnames = list(sheets.keys())

        def __getitem__(self, name):
            return self._sheets[name]

    wb = _WB(
        {
            "Summary": [["Total", "Count"]],
            "Dec_Tx_Data": [["TERMID", "TRANDATE", "AMOUNT", "MASK_PAN", "RESPCODE"]],
            "Mills_List": [["TERMINAL_ID", "MILL_NAME", "REGION"]],
        }
    )
    assert detect_best_sheet(wb, kind="transactions") == "Dec_Tx_Data"
    assert detect_best_sheet(wb, kind="mills") == "Mills_List"
    assert detect_best_sheet(wb, kind="transactions", requested="Summary") == "Summary"

    conn = open_sqlite(tmp_path / "mills_cmp.db")
    try:
        conn.executescript(
            """
            CREATE TABLE mills_profile(terminal_id TEXT PRIMARY KEY, region TEXT);
            CREATE TABLE mill_transactions(terminal_id TEXT, masked_pan TEXT, transaction_day TEXT, amount_cents INTEGER, transaction_status TEXT);
            INSERT INTO mills_profile VALUES ('CO1', 'الأقصر');
            INSERT INTO mill_transactions VALUES ('CO1', '1234', '2026-12-05', 50000, 'Success');
            """
        )
        rows = month_comparison(conn, "الأقصر", "2026-12-01", "2026-12-07", n=6)
        assert [r["month"] for r in rows] == ["2026-12"]
    finally:
        conn.close()
