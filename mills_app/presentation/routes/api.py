from flask import Blueprint, jsonify
from mills_app.infrastructure.db import conn
from mills_app.infrastructure.repositories.mills_repository import append_where, conditions, duplicate_sql
from mills_app.presentation.context import current_region, month_range, params, region_filter

bp = Blueprint("api", __name__)


@bp.route("/api/openapi.json")
def openapi():
    paths = {
        p: {"get": {"summary": s, "responses": {"200": {"description": "Success"}}}}
        for p, s in [
            ("/", "Dashboard"),
            ("/transactions", "Search transactions"),
            ("/alerts", "Duplicate alerts"),
            ("/duplicates", "Detailed duplicate transactions"),
            ("/export/duplicates.xlsx", "Export duplicate transactions"),
            ("/mills", "Mill profiles"),
            ("/uploads", "Upload history and audit"),
            ("/api/import-jobs", "Background import progress"),
            ("/export/transactions.csv", "Export transactions"),
            ("/export/alerts.csv", "Export alerts"),
        ]
    }
    paths["/uploads"]["post"] = {
        "summary": "Upload XLSX; multipart fields file, kind=mills|transactions, sheet",
        "responses": {"302": {"description": "Redirect"}},
    }
    paths["/settings"] = {
        "post": {
            "summary": "Update duplicate window: day, exact, 5min",
            "responses": {"302": {"description": "Redirect"}},
        }
    }
    return jsonify({"openapi": "3.0.3", "info": {"title": "Mills Analytics API", "version": "1.0.0"}, "paths": paths})


@bp.route("/api/import-jobs")
def import_jobs_api():
    with conn() as c:
        jobs = [dict(r) for r in c.execute("SELECT * FROM import_jobs ORDER BY started_at DESC LIMIT 30")]
    return jsonify(jobs)


@bp.route("/api/stats")
def api_stats():
    start, end = month_range()
    with conn() as c:
        rf, ra = region_filter()
        r = c.execute(
            "SELECT COUNT(*) transactions,COALESCE(SUM(t.amount_cents),0)/100.0 amount_egp,COUNT(DISTINCT t.terminal_id) active_mills "
            "FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id"
            + (" WHERE " + rf + " AND " if rf else " WHERE ")
            + "t.transaction_day BETWEEN ? AND ?",
            ra + [start, end],
        ).fetchone()
    return jsonify(dict(r))


@bp.route("/api/transactions")
def api_transactions():
    p = params()
    where, args = conditions(p)
    rf, ra = region_filter()
    where = append_where(where, rf)
    args += ra
    with conn() as c:
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT t.id,t.terminal_id,t.masked_pan,t.transaction_date,t.amount_cents,t.transaction_status,t.refnum,m.mill_name "
                "FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id"
                + where
                + " ORDER BY t.id DESC LIMIT 1000",
                args,
            )
        ]
    return jsonify(rows)


@bp.route("/api/alerts")
def api_alerts():
    region = current_region()
    start, end = month_range()
    with conn() as c:
        window = c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
        dup_sql, dup_args = duplicate_sql(window, region, start, end)
        rows = [dict(r) for r in c.execute(dup_sql + " LIMIT 1000", dup_args)]
    return jsonify(rows)
