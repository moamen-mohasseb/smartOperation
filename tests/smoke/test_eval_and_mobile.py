from __future__ import annotations

from pathlib import Path

from flask import Flask

from smart.infrastructure.db.evaluation_repo import SQLiteEvaluationRepo
from smart.infrastructure.db.sqlite_uow import open_sqlite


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
