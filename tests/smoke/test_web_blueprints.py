from __future__ import annotations

import re
from pathlib import Path

from flask import Blueprint, Flask, g, render_template, render_template_string, session

import reserve as reserve_mod
import settlements as settlements_mod
from smart.infrastructure.db.sqlite_uow import open_sqlite


def _make_app(db_path: Path) -> Flask:
    root = Path(__file__).resolve().parents[2]
    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.secret_key = "test-secret"

    # Minimal stub blueprint endpoints referenced by templates
    cash_stub = Blueprint("cash", __name__, url_prefix="/cash")

    @cash_stub.route("/daily-entry")
    def daily_entry():
        return "daily-entry"

    @cash_stub.route("/import")
    def import_page():
        return "import"

    @cash_stub.route("/detail/<int:entry_id>")
    def detail_page(entry_id: int):
        return f"detail-{entry_id}"

    @cash_stub.route("/edit/<int:entry_id>")
    def edit_page(entry_id: int):
        return f"edit-{entry_id}"

    app.register_blueprint(cash_stub)

    def render(title: str, body: str, **kw):
        inner = render_template(body, **kw) if body.endswith(".html") else render_template_string(body, **kw)
        return render_template_string("<h1>{{title}}</h1>" + inner, title=title)

    @app.before_request
    def inject_actor():
        role = session.get("role")
        if role == "manager":
            g.section_perms = {"settlements_view", "settlements_edit", "cash_view", "cash_edit"}
        elif role == "staff":
            g.section_perms = set()
            g.staff_settlement_view = True

    app.register_blueprint(settlements_mod.bp)
    app.register_blueprint(reserve_mod.bp)
    settlements_mod.setup(str(db_path), render)
    reserve_mod.setup(str(db_path), render)
    return app


def _seed_db(db_path: Path) -> None:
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
            """
        )
        conn.execute("INSERT INTO employees(id, name) VALUES(1, 'صباح مسعود')")
        conn.execute("INSERT INTO cash_months(id, year, month, opening) VALUES(1, 2026, 11, 2000.0)")
        conn.execute(
            "INSERT INTO cash_entries(id, month_id, entry_date, description, category, cash_in, cash_out) "
            "VALUES(1, 1, '2026-11-02', 'عهدة صباح', 'عهدة', 0.0, 1000.0)"
        )
        conn.execute(
            "INSERT INTO staff_advances(id, employee_id, amount_cents, paid_date, cash_entry_id) "
            "VALUES(1, 1, 50000, '2026-11-02', 1)"
        )
        conn.execute(
            "INSERT INTO staff_advances(id, employee_id, amount_cents, paid_date, cash_entry_id) "
            "VALUES(2, 1, 50000, '2026-11-02', 1)"
        )
        conn.execute(
            "INSERT INTO staff_spending(id, advance_id, spend_date, payee, category, description, invoice, amount_cents, status) "
            "VALUES(1, 1, '2026-11-05', 'محطة', 'بنزين وزيوت', 'بنزين', '1', 28350, 'approved')"
        )
        conn.execute(
            "INSERT INTO staff_spending(id, advance_id, spend_date, payee, category, description, invoice, amount_cents, status) "
            "VALUES(2, 2, '2026-11-05', 'محطة', 'بنزين وزيوت', 'بنزين', '1', 11650, 'approved')"
        )
        conn.commit()
    finally:
        conn.close()


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf"\s+value="([^"]+)"', html)
    assert match, "CSRF token input not found in HTML"
    return match.group(1)


def test_settlements_and_reserve_smoke_flows(tmp_path: Path):
    db_path = tmp_path / "smoke.db"
    _seed_db(db_path)
    app = _make_app(db_path)
    client = app.test_client()

    with client.session_transaction() as sess:
        sess["role"] = "manager"
        sess["account"] = "manager"

    # Home and current period render cleanly (previously crashed with NameError / BuildError!)
    home_res = client.get("/cash/settlements/")
    assert home_res.status_code == 200
    csrf_tok = _extract_csrf(home_res.get_data(as_text=True))

    cur_res = client.get("/cash/settlements/current")
    assert cur_res.status_code == 200
    cur_html = cur_res.get_data(as_text=True)
    assert "400.00" in cur_html
    assert "283.50 + 116.50" in cur_html
    assert "/cash/settlements/spending/1/date" in cur_html

    # Update spending date works for split parts
    upd = client.post(
        "/cash/settlements/spending/1/date",
        data={"csrf": csrf_tok, "spend_ids": "1,2", "spend_date": "2026-11-06", "return_sid": ""},
        follow_redirects=False,
    )
    assert upd.status_code == 302

    # CSRF check rejects missing token on reserve POST
    bad_reserve = client.post("/reserve/", data={"action": "opening", "opening": "100", "opening_date": "2026-11-01"})
    assert bad_reserve.status_code == 400

    # Reserve full flow
    res_get = client.get("/reserve/")
    assert res_get.status_code == 200
    r_csrf = _extract_csrf(res_get.get_data(as_text=True))
    res_post = client.post(
        "/reserve/",
        data={"csrf": r_csrf, "action": "opening", "opening": "500.00", "opening_date": "2026-11-01"},
        follow_redirects=True,
    )
    assert res_post.status_code == 200
    assert "500.00" in res_post.get_data(as_text=True)
    assert client.get("/reserve/export.csv").status_code == 200

    # Staff can view settlements read-only, cannot settle or access reserve
    with client.session_transaction() as sess:
        sess["role"] = "staff"
        sess["account"] = "staff"
    assert client.get("/cash/settlements/").status_code == 200
    assert client.get("/reserve/").status_code == 403
    assert client.post("/cash/settlements/settle", data={"csrf": csrf_tok}).status_code == 403
