from __future__ import annotations

import sys
import types
from pathlib import Path

from smart.infrastructure.db.mill_merchant_link_repo import ensure_fk_columns
from smart.infrastructure.db.sqlite_uow import open_sqlite


class _FakeSheet:
    def __init__(self, rows):
        self._rows = rows

    def iter_rows(self, values_only=True):
        return iter(self._rows)


class _FakeWorkbook:
    def __init__(self, rows):
        self.worksheets = [_FakeSheet(rows)]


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


def _init_merchant_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE mills_profile(
            terminal_id TEXT PRIMARY KEY,
            mill_name TEXT NOT NULL,
            region TEXT DEFAULT '',
            status TEXT DEFAULT 'نشط'
        );
        CREATE TABLE mch_batches(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT, filename TEXT, uploaded_at TEXT,
            rows_total INTEGER DEFAULT 0, rows_new INTEGER DEFAULT 0,
            rows_updated INTEGER DEFAULT 0, rows_skipped INTEGER DEFAULT 0,
            details TEXT
        );
        CREATE TABLE mch_merchants(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            governorate TEXT, name_ar TEXT, name_en TEXT, manager TEXT, activity TEXT, service TEXT,
            replacement_code TEXT, machine_code TEXT, address TEXT, machine_type TEXT, machine_serial TEXT,
            phone TEXT, commercial_reg TEXT, tax_card TEXT, license TEXT, national_id TEXT, email TEXT,
            iban TEXT, bank TEXT, contract_date TEXT, guarantor_code TEXT, mid_card TEXT,
            contract_status TEXT, notes TEXT, mcc TEXT, rate TEXT,
            rejected INTEGER DEFAULT 0, reject_reason TEXT, rejected_at TEXT,
            has_request INTEGER DEFAULT 0, has_response INTEGER DEFAULT 0,
            request_batch_id INTEGER, response_batch_id INTEGER,
            raw_request TEXT, raw_response TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE mch_merchant_keys(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER, key_type TEXT, tid TEXT, mid TEXT, batch_id INTEGER, created_at TEXT
        );
        CREATE TABLE mch_transactions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER, op_type TEXT, service_type TEXT, mask_pan TEXT, msgtype TEXT,
            acceptor_name TEXT, amount REAL, refnum TEXT, respcode TEXT, trandate TEXT,
            entityid TEXT, termid TEXT, local_time TEXT, local_date TEXT, address1 TEXT,
            merchant_id INTEGER, gov TEXT
        );
        CREATE TABLE mch_edit_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER, field TEXT, old_value TEXT, new_value TEXT,
            changed_by TEXT, changed_at TEXT
        );
        """
    )
    ensure_fk_columns(conn)


HEADERS = [
    "#", "التاجر", "الاسم الإنجليزي", "الحالة", "سبب الرفض", "الرقم القومي", "الهاتف", "المحافظة",
    "النشاط", "الخدمة", "العنوان", "نوع الماكينة", "مسلسل الماكينة", "كود ضامن", "البنك", "IBAN",
    "TID CICO (H)", "TID PSP (SM)", "كود المطحن (FK)", "عدد العمليات", "إجمالي المبلغ",
]


def test_detects_and_updates_from_exported_merchants_file(tmp_path: Path):
    _ensure_openpyxl_stub()
    from merchant_app.application.import_service import detect, process_merchants_export

    conn = open_sqlite(tmp_path / "mch_export.db")
    try:
        _init_merchant_tables(conn)
        conn.executescript(
            """
            INSERT INTO mills_profile(terminal_id, mill_name, region, status) VALUES
                ('CO000501', 'مطحن النور', 'الأقصر', 'نشط');
            INSERT INTO mch_merchants(id, governorate, name_ar, name_en, manager, national_id, phone, activity, service, address, machine_type, machine_serial, guarantor_code, bank, iban, notes, has_request, has_response) VALUES
                (1, 'القاهرة', 'متجر الهدى', 'Hoda Store', 'أحمد علي', '29901011234567', '01012345678', 'بقالة', 'CICO', 'شارع النيل', 'PAX', 'SN111', 'G1', 'الأهلي', 'EG1234', 'لا تمسحني', 1, 1),
                (2, 'الجيزة', 'محل السعادة', 'Saada', 'محمد حسن', '29505051234567', '01122334455', 'ملابس', 'PSP', 'الدقي', 'PAX', 'SN222', 'G2', 'مصر', 'EG5678', '', 1, 1);
            INSERT INTO mch_merchant_keys(merchant_id, key_type, tid, mid, created_at) VALUES
                (1, 'CICO', 'HH000100', '1001', '2026-12-01'),
                (2, 'PSP', 'SM000200', '2002', '2026-12-01');
            INSERT INTO mch_transactions(op_type, service_type, amount, refnum, termid, local_date, merchant_id, gov) VALUES
                ('CICO', 'Cash Out', 500.0, 'R1', 'HH000100', '2026-12-10', 1, 'القاهرة');
            """
        )

        # 1. Exact same exported data (with Excel float/stripped-zero quirks) -> 0 updates!
        same_wb = _FakeWorkbook(
            [
                HEADERS,
                [1, "متجر الهدى", "Hoda Store", "تم الرد", "", 29901011234567.0, 1012345678.0, "القاهرة", "بقالة", "CICO", "شارع النيل", "PAX", "SN111", "G1", "الأهلي", "EG1234", "HH000100", "", "", 1, 500],
                [2, "محل السعادة", "Saada", "تم الرد", "", "29505051234567", "01122334455", "الجيزة", "ملابس", "PSP", "الدقي", "PAX", "SN222", "G2", "مصر", "EG5678", "", "SM000200", "", 0, 0],
            ]
        )
        kind, info = detect("merchants.xlsx", same_wb)
        assert kind == "merchants_export"
        res_same = process_merchants_export(conn, "merchants.xlsx", info, changed_by="tester")
        assert res_same["new"] == 0
        assert res_same["updated"] == 0
        assert res_same["skipped"] == 2
        assert conn.execute("SELECT COUNT(*) FROM mch_edit_log").fetchone()[0] == 0

        # 2. Edited exported file: updates merchant #1 fields, adds H key, links mill FK,
        #    refuses stolen key SM000200, INSERTS missing #999 with exact ID, ignores unknown mill CO_BAD
        edited_wb = _FakeWorkbook(
            [
                HEADERS,
                [1, "متجر الهدى الحديث", "Hoda Store", "تم الرد", "", "29901011234567", "01099998888", "اسيوط", "بقالة", "CICO", "شارع النيل", "PAX", "SN111", "G1", "الأهلي", "EG1234", "HH000100 HH000101", "SM000200", "CO000501 CO_BAD", 1, 500],
                [999, "تاجر جديد من السيرفر", "New Server Merchant", "تم الرد", "", "29801011234567", "01234567890", "الأقصر", "مطاحن", "PSP", "شارع المحطة", "PAX", "SN999", "G9", "الأهلي", "EG9999", "", "SM000999", "CO000501", 0, 0],
            ]
        )
        kind, info = detect("merchants_edited.xlsx", edited_wb)
        assert kind == "merchants_export"
        res = process_merchants_export(conn, "merchants_edited.xlsx", info, changed_by="admin")
        conn.commit()

        assert res["new"] == 1
        assert res["updated"] == 1
        assert res["skipped"] == 0
        assert "جديد (مضاف): 1" in res["extra"]
        assert "مفاتيح مضافة: 2" in res["extra"]
        assert "مفاتيح مرفوضة/لتاجر آخر: 1" in res["extra"]
        assert "مطاحن مربوطة: 2" in res["extra"]
        assert "مطاحن غير مسجلة: 1" in res["extra"]

        m999 = conn.execute("SELECT * FROM mch_merchants WHERE id=999").fetchone()
        assert m999 is not None
        assert m999["name_ar"] == "تاجر جديد من السيرفر"
        assert m999["governorate"] == "الأقصر"
        assert m999["phone"] == "01234567890"
        assert m999["has_response"] == 1
        assert m999["mill_terminal_id"] == "CO000501"
        assert conn.execute("SELECT merchant_id FROM mch_merchant_keys WHERE tid='SM000999'").fetchone()[0] == 999

        m1 = conn.execute("SELECT * FROM mch_merchants WHERE id=1").fetchone()
        assert m1["name_ar"] == "متجر الهدى الحديث"
        assert m1["phone"] == "01099998888"
        assert m1["governorate"] == "أسيوط"
        # Unexported columns must NOT be wiped
        assert m1["manager"] == "أحمد علي"
        assert m1["notes"] == "لا تمسحني"
        # FK columns synced bidirectionally
        assert m1["mill_terminal_id"] == "CO000501"
        assert conn.execute("SELECT merchant_id FROM mills_profile WHERE terminal_id='CO000501'").fetchone()[0] == 999
        # Transaction gov updated automatically
        assert conn.execute("SELECT gov FROM mch_transactions WHERE merchant_id=1").fetchone()[0] == "أسيوط"
        # Merchant #2 still owns SM000200 (never stolen!)
        assert conn.execute("SELECT merchant_id FROM mch_merchant_keys WHERE tid='SM000200'").fetchone()[0] == 2
        # Merchant #1 gained HH000101 while keeping HH000100 + MID 1001
        m1_keys = {r["tid"]: r["mid"] for r in conn.execute("SELECT tid, mid FROM mch_merchant_keys WHERE merchant_id=1")}
        assert m1_keys == {"HH000100": "1001", "HH000101": None}
        # Edit log captured all 3 field edits with author
        log_fields = {(r["field"], r["changed_by"]) for r in conn.execute("SELECT field, changed_by FROM mch_edit_log WHERE merchant_id=1")}
        assert log_fields == {("name_ar", "admin"), ("phone", "admin"), ("governorate", "admin")}
    finally:
        conn.close()


def test_detects_legacy_exported_merchants_without_mill_fk_column():
    _ensure_openpyxl_stub()
    from merchant_app.application.import_service import detect

    legacy_headers = [h for h in HEADERS if h != "كود المطحن (FK)"]
    wb = _FakeWorkbook(
        [
            legacy_headers,
            [1, "متجر قديم", "", "تم الرد", "", "", "", "القاهرة", "", "", "", "", "", "", "", "", "HH1", "SM1", 0, 0],
        ]
    )
    kind, _ = detect("merchants_old.xlsx", wb)
    assert kind == "merchants_export"


def test_imports_missing_mills_from_alternate_export_headers(tmp_path: Path):
    _ensure_openpyxl_stub()
    from merchant_app.application.import_service import detect, process_merchants_export

    conn = open_sqlite(tmp_path / "mch_alt.db")
    try:
        _init_merchant_tables(conn)
        conn.execute(
            "INSERT INTO mch_merchants(id, name_ar, governorate, has_request, has_response) VALUES(61, 'محمود محمد فتحي محمد', 'الأقصر', 1, 1)"
        )
        alt_headers = [
            "#", "التاجر (عربي)", "Merchant (English)", "الرقم القومي", "الهاتف",
            "المحافظة", "النشاط", "CICO (HH) مفاتيح", "PSP (SM) مفاتيح", "الحالة", "العدد",
        ]
        wb = _FakeWorkbook(
            [
                alt_headers,
                [67, "مطحن سلندرات اسنا - اسنا", "Mathan Salandarat Esna - Esna", "26801142100135", "01143794474", "الأقصر", "مطحن", "", "SM000762", "تم الرد", 5],
                [66, "مطحن سلندرات ارمنت - طيبه", "Mathan Salandarat Armant - Tiba", "27907242700411", "01147098038", "الأقصر", "مطحن", "", "SM000761", "تم الرد", 18],
                [65, "مطحن سلندرات الأقصر - مطحن الاتحاد", "Mathan Salandarat Al-Aqsur - Al-Ittihad", "29509150400138", "01017655854", "الأقصر", "مطحن", "", "SM000760", "تم الرد", 1],
                [61, "محمود محمد فتحي محمد", "Mahmoud Mohamed Fathy Mahmoud", "29709102703454", "01012003738", "الأقصر", "بقاله", "HH001349", "SM001215", "تم الرد", 55],
                ["الإجمالي", 4, "", "", "", "", "", "", "", "", 79],
            ]
        )
        kind, info = detect("merchants_luxor.xlsx", wb)
        assert kind == "merchants_export"
        res = process_merchants_export(conn, "merchants_luxor.xlsx", info, changed_by="admin")
        conn.commit()

        assert res["new"] == 3
        assert res["updated"] == 1
        assert res["skipped"] == 1  # summary footer row safely skipped
        keys = {
            r["tid"]: r["merchant_id"]
            for r in conn.execute("SELECT tid, merchant_id FROM mch_merchant_keys")
        }
        assert keys["SM000762"] == 67
        assert keys["SM000761"] == 66
        assert keys["SM000760"] == 65
        assert keys["HH001349"] == 61
        assert keys["SM001215"] == 61
    finally:
        conn.close()
