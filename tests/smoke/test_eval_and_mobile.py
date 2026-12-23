from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from flask import Flask

import mobile as mobile_mod
from mills_app.infrastructure.repositories.mills_repository import duplicate_sql, month_comparison
from smart.infrastructure.db.evaluation_repo import SQLiteEvaluationRepo
from smart.infrastructure.db.sqlite_uow import open_sqlite


def test_mobile_mills_route_unpacks_duplicate_sql_tuple(tmp_path: Path):
    db_path = tmp_path / "mobile_mills.db"
    conn = open_sqlite(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE mills_profile(terminal_id TEXT PRIMARY KEY, mill_name TEXT, region TEXT);
            CREATE TABLE mill_transactions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, terminal_id TEXT, masked_pan TEXT,
                transaction_date TEXT, transaction_day TEXT, amount_cents INTEGER,
                transaction_status TEXT
            );
            CREATE TABLE mills_settings(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO mills_settings VALUES('duplicate_window', 'day');
            INSERT INTO mills_profile VALUES('T1', 'مطحن الأقصر', 'الأقصر');
            INSERT INTO mill_transactions(terminal_id, masked_pan, transaction_date, transaction_day, amount_cents, transaction_status)
            VALUES
                ('T1', '1234', '2026-12-20 10:00:00', '2026-12-20', 10000, 'Success'),
                ('T1', '1234', '2026-12-20 10:05:00', '2026-12-20', 10000, 'Success');
            """
        )
        conn.commit()
    finally:
        conn.close()

    app = Flask(__name__)
    app.secret_key = "test-secret"

    @app.route("/smart-logo.png")
    def logo_file():
        return "logo"

    app.register_blueprint(mobile_mod.bp)

    def _conn_ctx():
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            c = open_sqlite(db_path)
            try:
                yield c
            finally:
                c.close()

        return _cm()

    fake_mills = SimpleNamespace(
        conn=_conn_ctx,
        duplicate_sql=duplicate_sql,
        month_comparison=month_comparison,
    )
    mobile_mod.setup(fake_mills, None, str(db_path), lambda: {"mills_view"})

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["role"] = "manager"
        sess["account"] = "manager"

    res = client.get("/m/mills?month=2026-12")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "مطحن الأقصر" in html
    assert "200.00" in html


def test_evaluation_repo_batch_loads_scores(tmp_path: Path):
    db_path = tmp_path / "eval.db"
    conn = open_sqlite(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE roles(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE employees(id INTEGER PRIMARY KEY, name TEXT, role_id INTEGER, active INTEGER DEFAULT 1);
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE evaluations(id INTEGER PRIMARY KEY, employee_id INTEGER, year INTEGER, month INTEGER, updated_at TEXT);
            CREATE TABLE scores(id INTEGER PRIMARY KEY, evaluation_id INTEGER, category TEXT, weight REAL, rating INTEGER);
            INSERT INTO settings VALUES('functional_weight', '60'), ('personal_weight', '40');
            INSERT INTO roles VALUES(1, 'موظف');
            INSERT INTO employees VALUES(1, 'أحمد', 1, 1), (2, 'منى', 1, 1);
            INSERT INTO evaluations VALUES(10, 1, 2026, 11, '2026-11-30'), (11, 2, 2026, 11, '2026-11-30');
            INSERT INTO scores VALUES(1, 10, 'وظيفية', 100, 5), (2, 11, 'شخصية', 100, 4);
            """
        )
        repo = SQLiteEvaluationRepo(conn)
        assert repo.get_weights() == (60.0, 40.0)
        repo.set_weights(70.0, 30.0)
        assert repo.get_weights() == (70.0, 30.0)
        evs = repo.list_evaluations_for_year(2026)
        assert len(evs) == 2
        grouped = repo.scores_by_evaluation_ids([int(e["id"]) for e in evs])
        assert len(grouped[10]) == 1 and grouped[10][0]["rating"] == 5
        assert len(grouped[11]) == 1 and grouped[11][0]["rating"] == 4
        assert repo.scores_by_evaluation_ids([]) == {}
    finally:
        conn.close()


def test_extracted_base_template_and_static_css_exist():
    root = Path(__file__).resolve().parents[2]
    base_html = root / "templates" / "base.html"
    smart_css = root / "static" / "smart.css"
    assert base_html.is_file()
    assert smart_css.is_file()
    assert "smart.css" in base_html.read_text(encoding="utf-8")
    assert "--navy:#12243b" in smart_css.read_text(encoding="utf-8")

    # Quick template syntax verification
    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.jinja_env.get_template("base.html")
