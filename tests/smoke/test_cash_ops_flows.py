from __future__ import annotations

import re
from pathlib import Path

from flask import Flask, g, render_template, render_template_string, session

import allowances as allowances_mod
import cash_routes as cash_mod
import settlements as settlements_mod
import staff_requests as requests_mod
from smart.infrastructure.db.sqlite_uow import open_sqlite
from tools.fix_cash_dates import find_date_fixes


def _make_full_ops_app(db_path: Path, base_dir: Path) -> Flask:
    root = Path(__file__).resolve().parents[2]
    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.secret_key = "test-secret"

    @app.route("/")
    def main_sections():
        return "home"

    def render(title: str, body: str, **kw):
        inner = render_template(body, **kw) if body.endswith(".html") else render_template_string(body, **kw)
        return render_template_string("<h1>{{title}}</h1>" + inner, title=title)

    @app.before_request
    def inject_actor():
        role = session.get("role")
        if role == "manager":
            g.section_perms = {
                "cash_view",
                "cash_edit",
                "settlements_view",
                "settlements_edit",
                "allowances_view",
                "allowances_edit",
                "requests_view",
                "requests_edit",
            }
        elif role == "staff":
            g.section_perms = set()

    @app.context_processor
    def inject_perms():
        return {"user_perms": getattr(g, "section_perms", set())}

    conn = open_sqlite(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE employees(id INTEGER PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
            INSERT INTO employees(id, name) VALUES(1, 'صباح مسعود');
            """
        )
        conn.commit()
    finally:
        conn.close()

    app.register_blueprint(cash_mod.bp)
    app.register_blueprint(allowances_mod.bp)
    app.register_blueprint(requests_mod.bp)
    app.register_blueprint(settlements_mod.bp)

    cash_mod.setup(str(db_path), str(base_dir), render)
    allowances_mod.setup(str(db_path), render)
    requests_mod.setup(str(db_path), render)
    settlements_mod.setup(str(db_path), render)
    return app


def _grab(html: str, field: str) -> str:
    m = re.search(rf'name="{field}"\s+value="([^"]+)"', html)
    assert m, f"token field {field} not found"
    return m.group(1)


def test_end_to_end_cash_allowances_and_requests_flows(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    app = _make_full_ops_app(db_path, tmp_path)
    client = app.test_client()

    # Manager logs in and grants 2 advances to employee 1
    with client.session_transaction() as sess:
        sess["role"] = "manager"
        sess["account"] = "manager"

    adv_page = client.get("/advances/")
    assert adv_page.status_code == 200
    csrf_tok = _grab(adv_page.get_data(as_text=True), "csrf_token")

    assert client.post(
        "/advances/give",
        data={"csrf_token": csrf_tok, "employee_id": "1", "paid_date": "2026-11-01", "amount": "283.50", "voucher": "V1"},
    ).status_code == 302
    assert client.post(
        "/advances/give",
        data={"csrf_token": csrf_tok, "employee_id": "1", "paid_date": "2026-11-02", "amount": "500.00", "voucher": "V2"},
    ).status_code == 302

    # Missing CSRF on give is rejected
    assert client.post(
        "/advances/give", data={"employee_id": "1", "paid_date": "2026-11-02", "amount": "50"}
    ).status_code == 400

    # Linked cash entry cannot be edited directly in cash ledger
    edit_res = client.get("/cash/entry/1/edit", follow_redirects=False)
    assert edit_res.status_code == 302
    assert "/advances/" in edit_res.headers["Location"]

    # Non-linked daily cash entry rejects missing CSRF
    assert client.post(
        "/cash/daily-entry?year=2026&month=11",
        data={
            "entry_date": "2026-11-03",
            "description": "بدون توكن",
            "category": "بوفيه",
            "cash_in": "0",
            "cash_out": "10.00",
        },
    ).status_code == 400

    # Non-linked daily cash entry + line item works cleanly with CSRF token
    daily_get = client.get("/cash/daily-entry?year=2026&month=11")
    assert daily_get.status_code == 200
    c_csrf = _grab(daily_get.get_data(as_text=True), "csrf_token")
    create_res = client.post(
        "/cash/daily-entry?year=2026&month=11",
        data={
            "csrf_token": c_csrf,
            "entry_date": "2026-11-03",
            "description": "شراء مستلزمات",
            "category": "بوفيه",
            "cash_in": "0",
            "cash_out": "100.00",
        },
        follow_redirects=False,
    )
    assert create_res.status_code == 302
    assert "/cash/detail/3" in create_res.headers["Location"]
    assert client.post(
        "/cash/detail/3",
        data={"csrf_token": c_csrf, "action": "add", "item_name": "شاي", "quantity": "2", "unit": "علبة", "unit_price": "50"},
    ).status_code == 302

    # Editing an existing non-linked cash entry to 0 saves cleanly (no 400 Bad Request)
    edit_zero_res = client.post(
        "/cash/entry/3/edit",
        data={
            "csrf_token": c_csrf,
            "entry_date": "2026-11-03",
            "description": "شراء مستلزمات",
            "category": "بوفيه",
            "cash_in": "0",
            "cash_out": "0",
        },
        follow_redirects=False,
    )
    assert edit_zero_res.status_code == 302
    assert "/cash/ledger" in edit_zero_res.headers["Location"]
    with open_sqlite(db_path) as c:
        row3 = c.execute("SELECT cash_in, cash_out FROM cash_entries WHERE id=3").fetchone()
        assert row3["cash_in"] == 0.0
        assert row3["cash_out"] == 0.0
    # Restore cash_out=100.00 before subsequent review-cancel assertion
    assert client.post(
        "/cash/entry/3/edit",
        data={
            "csrf_token": c_csrf,
            "entry_date": "2026-11-03",
            "description": "شراء مستلزمات",
            "category": "بوفيه",
            "cash_in": "0",
            "cash_out": "100.00",
        },
    ).status_code == 302

    # Staff records a pooled expense split across advances 1 & 2 (FIFO: 283.50 + 116.50 = 400.00)
    with client.session_transaction() as sess:
        sess["role"] = "staff"
        sess["account"] = "staff"
        sess["staff_employee"] = 1

    exp_get = client.get("/advances/expense")
    assert exp_get.status_code == 200
    s_csrf = _grab(exp_get.get_data(as_text=True), "csrf_token")
    assert client.post(
        "/advances/expense",
        data={
            "csrf_token": s_csrf,
            "spend_date": "2026-11-05",
            "amount": "400.00",
            "payee": "محطة بنزين",
            "category": "بنزين وزيوت",
            "description": "بنزين",
        },
    ).status_code == 302

    with open_sqlite(db_path) as c:
        parts = c.execute("SELECT advance_id, amount_cents FROM staff_spending ORDER BY id").fetchall()
        assert [(p["advance_id"], p["amount_cents"]) for p in parts] == [(1, 28350), (2, 11650)]

    # Staff submits an advance request AND a review request for cash entry #3
    req_get = client.get("/staff-cash/requests")
    assert req_get.status_code == 200
    r_csrf = _grab(req_get.get_data(as_text=True), "csrf")

    assert client.post(
        "/staff-cash/request-advance",
        data={"csrf": r_csrf, "amount": "200.00", "purpose": "مصروفات نقل"},
    ).status_code == 302
    assert client.post(
        "/staff-cash/request-review",
        data={"csrf": r_csrf, "cash_entry_id": "3", "note": "المبلغ يحتاج إلغاء"},
    ).status_code == 302

    # Manager screen renders WITHOUT BuildError (staff_requests.decide now exists!)
    with client.session_transaction() as sess:
        sess["role"] = "manager"
        sess["account"] = "manager"

    mgr_page = client.get("/staff-cash/manager")
    assert mgr_page.status_code == 200
    mgr_html = mgr_page.get_data(as_text=True)
    assert "/staff-cash/manager/1/decide" in mgr_html
    m_csrf = _grab(mgr_html, "csrf")

    # Approve advance request #1 and verify it deducts from treasury AND credits employee balance
    with open_sqlite(db_path) as c:
        before_balance = allowances_mod.employee_balance(c, 1)
        before_cash_count = c.execute("SELECT COUNT(*) FROM cash_entries").fetchone()[0]

    assert client.post(
        "/staff-cash/manager/1/decide",
        data={"csrf": m_csrf, "decision": "approved", "manager_note": "موافق"},
    ).status_code == 302

    with open_sqlite(db_path) as c:
        req1 = c.execute("SELECT * FROM staff_cash_requests WHERE id=1").fetchone()
        assert req1["status"] == "approved"
        assert req1["advance_id"] is not None
        adv = c.execute("SELECT * FROM staff_advances WHERE id=?", (req1["advance_id"],)).fetchone()
        assert adv is not None
        assert adv["employee_id"] == 1
        assert adv["amount_cents"] == 20000
        assert adv["voucher"] == "REQ-1"
        assert adv["note"] == "مصروفات نقل"
        assert adv["cash_entry_id"] is not None
        cash_entry = c.execute("SELECT * FROM cash_entries WHERE id=?", (adv["cash_entry_id"],)).fetchone()
        assert cash_entry is not None
        assert cash_entry["cash_in"] == 0.0
        assert cash_entry["cash_out"] == 200.0
        assert cash_entry["category"] == "عهدة"
        assert cash_entry["payee"] == "صباح مسعود"
        assert cash_entry["voucher"] == "REQ-1"
        assert c.execute("SELECT COUNT(*) FROM cash_entries").fetchone()[0] == before_cash_count + 1
        after_balance = allowances_mod.employee_balance(c, 1)
        assert after_balance["received"] == before_balance["received"] + 20000
        assert after_balance["remaining"] == before_balance["remaining"] + 20000

    # Re-deciding an already approved request is rejected with 409
    assert client.post(
        "/staff-cash/manager/1/decide",
        data={"csrf": m_csrf, "decision": "approved", "manager_note": "تكرار"},
    ).status_code == 409

    # Rejecting an advance request creates neither an advance nor a cash deduction
    with client.session_transaction() as sess:
        sess["role"] = "staff"
        sess["account"] = "staff"
        sess["staff_employee"] = 1
    assert client.post(
        "/staff-cash/request-advance",
        data={"csrf": r_csrf, "amount": "150.00", "purpose": "طلب مرفوض"},
    ).status_code == 302
    with client.session_transaction() as sess:
        sess["role"] = "manager"
        sess["account"] = "manager"
    with open_sqlite(db_path) as c:
        before_reject_balance = allowances_mod.employee_balance(c, 1)
        before_reject_cash_count = c.execute("SELECT COUNT(*) FROM cash_entries").fetchone()[0]
        before_reject_adv_count = c.execute("SELECT COUNT(*) FROM staff_advances").fetchone()[0]
    assert client.post(
        "/staff-cash/manager/3/decide",
        data={"csrf": m_csrf, "decision": "rejected", "manager_note": "غير لازم"},
    ).status_code == 302
    with open_sqlite(db_path) as c:
        req3 = c.execute("SELECT * FROM staff_cash_requests WHERE id=3").fetchone()
        assert req3["status"] == "rejected"
        assert req3["advance_id"] is None
        assert c.execute("SELECT COUNT(*) FROM cash_entries").fetchone()[0] == before_reject_cash_count
        assert c.execute("SELECT COUNT(*) FROM staff_advances").fetchone()[0] == before_reject_adv_count
        assert allowances_mod.employee_balance(c, 1)["remaining"] == before_reject_balance["remaining"]

    # Cancel cash entry #3 via review request #2 (soft-cancel keeps row, zeroes amount, logs audit)
    assert client.post(
        "/staff-cash/manager/2/review-action",
        data={"csrf": m_csrf, "action": "cancel", "manager_note": "إلغاء مكرر"},
    ).status_code == 302

    with open_sqlite(db_path) as c:
        row = c.execute("SELECT cash_out, is_cancelled FROM cash_entries WHERE id=3").fetchone()
        assert row["cash_out"] == 0.0
        assert row["is_cancelled"] == 1
        assert c.execute("SELECT COUNT(*) FROM staff_cash_review_log WHERE action='cancel'").fetchone()[0] == 1


def test_fix_cash_dates_cli_finds_unambiguous_dm_swap(tmp_path: Path):
    db_path = tmp_path / "dates.db"
    conn = open_sqlite(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE cash_months(id INTEGER PRIMARY KEY, year INTEGER, month INTEGER);
            CREATE TABLE cash_entries(
                id INTEGER PRIMARY KEY, month_id INTEGER, entry_date TEXT,
                raw_date TEXT, date_quality TEXT, warning TEXT, source_row INTEGER
            );
            INSERT INTO cash_months VALUES(1, 2026, 11);
            INSERT INTO cash_entries VALUES(1, 1, '2026-05-11', '11/05/2026', 'exact', 'التاريخ خارج الفترة المحاسبية', 10);
            """
        )
        fixes = find_date_fixes(conn)
        assert fixes == [(1, "2026-05-11", "2026-11-05", "")]
    finally:
        conn.close()
