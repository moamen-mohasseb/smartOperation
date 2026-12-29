import re
from flask import Blueprint, flash, jsonify, redirect, render_template, request, session

from mills_app.infrastructure.db import conn
from mills_app.infrastructure.repositories.mills_repository import (
    append_where, cards_analytics, conditions, duplicate_bucket, duplicate_sql,
    month_comparison, province_ranking, psp_mill_payments,
)
from mills_app.presentation.context import (
    DEFAULT_REGION, can, current_region, deny, is_luxor_staff, month_range, params, region_filter,
)
from smart.infrastructure.db.mill_merchant_link_repo import links_by_terminal

bp = Blueprint("analytics", __name__)


@bp.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


@bp.route("/select-month", methods=["POST"])
def select_month():
    month = request.form.get("month", "")
    if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        session["selected_month"] = month
    destination = request.form.get("next", "/")
    if not destination.startswith("/") or destination.startswith("//"):
        destination = "/"
    if not destination.startswith(request.script_root + "/") and request.script_root:
        destination = request.script_root + destination
    return redirect(destination)


@bp.route("/select-region", methods=["POST"])
def select_region():
    region = request.form.get("region", DEFAULT_REGION).strip()
    with conn() as c:
        valid = region == "الكل" or c.execute("SELECT 1 FROM mills_profile WHERE region=? LIMIT 1", (region,)).fetchone()
    if valid:
        session["selected_region"] = region
    destination = request.form.get("next", "/")
    if not destination.startswith("/") or destination.startswith("//"):
        destination = "/"
    if not destination.startswith(request.script_root + "/") and request.script_root:
        destination = request.script_root + destination
    return redirect(destination)


@bp.route("/")
def dashboard():
    region = current_region()
    filt, ra = region_filter()
    start, end = month_range()
    base = " WHERE t.transaction_day BETWEEN ? AND ?" + (" AND " + filt if filt else "")
    args = [start, end] + ra
    with conn() as c:
        totals = c.execute(
            "SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) amount,COUNT(DISTINCT t.terminal_id) mills "
            "FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base + " AND t.transaction_status='Success'",
            args,
        ).fetchone()
        last = c.execute(
            "SELECT MAX(t.transaction_day) FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base,
            args,
        ).fetchone()[0]
        today = (
            c.execute(
                "SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) amount,COUNT(DISTINCT t.terminal_id) mills "
                "FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base + " AND t.transaction_status='Success' AND t.transaction_day=?",
                args + [last],
            ).fetchone()
            if last
            else {"n": 0, "amount": 0, "mills": 0}
        )
        window = c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
        dup_sql, dup_args = duplicate_sql(window, region, start, end)
        alerts_row = c.execute(f"SELECT COUNT(*) AS n,COALESCE(SUM(copies-1),0) extra FROM ({dup_sql})", dup_args).fetchone()
        daily = [dict(r) for r in c.execute("SELECT t.transaction_day day,COUNT(*) n,ROUND(SUM(t.amount_cents)/100.0,2) amount FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base + " AND t.transaction_status='Success' GROUP BY t.transaction_day ORDER BY t.transaction_day", args)]
        top = [dict(r) for r in c.execute("SELECT m.mill_name name,t.terminal_id terminal,COUNT(*) n,ROUND(SUM(t.amount_cents)/100.0,2) amount FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base + " AND t.transaction_status='Success' GROUP BY t.terminal_id ORDER BY SUM(t.amount_cents) DESC LIMIT 10", args)]
        status = [dict(r) for r in c.execute("SELECT t.transaction_status name,COUNT(*) n FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base + " GROUP BY t.transaction_status", args)]
        hours = [dict(r) for r in c.execute("SELECT substr(t.local_time,1,2) hour,COUNT(*) n FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id" + base + " GROUP BY substr(t.local_time,1,2) ORDER BY hour", args)]
        mw, margs = region_filter("m")
        mills_count = c.execute("SELECT COUNT(*) FROM mills_profile m" + (" WHERE " + mw if mw else ""), margs).fetchone()[0]
        mill_detail = [
            dict(r)
            for r in c.execute(
                "SELECT m.terminal_id, m.mill_name, m.region, COUNT(t.id) AS operations, "
                "COALESCE(SUM(t.amount_cents),0) AS sales_cents, MAX(t.transaction_day) AS last_day "
                "FROM mills_profile m LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id "
                "  AND t.transaction_day BETWEEN ? AND ? AND t.transaction_status='Success' "
                + (" WHERE " + mw if mw else "")
                + " GROUP BY m.terminal_id,m.mill_name,m.region ORDER BY sales_cents DESC, operations DESC, m.mill_name, m.terminal_id",
                [start, end] + margs,
            )
        ]
        mill_summary = {"operations": sum(x["operations"] for x in mill_detail), "sales_cents": sum(x["sales_cents"] for x in mill_detail)}
        linked_merchants_by_term = links_by_terminal(c, [x["terminal_id"] for x in mill_detail])
        for item in mill_detail:
            item["linked_merchants"] = linked_merchants_by_term.get(item["terminal_id"], [])
        card_daily, card_summary = cards_analytics(c, start, end, region)
        province_rank = [] if is_luxor_staff() else province_ranking(c, start, end)
        month_cmp = month_comparison(c, region, start, end)
        psp_mills, psp_mills_summary = psp_mill_payments(c, start, end, region)
    return render_template(
        "dashboard.html",
        month_cmp=month_cmp, dday=int(end[8:10]), totals=totals, today=today, monthly=totals,
        last=last, alerts=alerts_row, top=top, daily=daily, status=status, hours=hours,
        mills=mills_count, window=window, mill_detail=mill_detail, mill_summary=mill_summary,
        card_daily=card_daily, card_summary=card_summary, province_rank=province_rank,
        psp_mills=psp_mills, psp_mills_summary=psp_mills_summary,
        can_view_merchants=can("merchants_view"),
    )


@bp.route("/transactions")
def transactions():
    p = params()
    page = max(1, int(request.args.get("page", "1")))
    size = 50
    where, args = conditions(p)
    rf, ra = region_filter()
    where = append_where(where, rf)
    args += ra
    with conn() as c:
        n = c.execute("SELECT COUNT(*) FROM mill_transactions t JOIN mills_profile m ON t.terminal_id=m.terminal_id" + where, args).fetchone()[0]
        rows = [dict(r) for r in c.execute("SELECT t.*,m.mill_name,m.region FROM mill_transactions t JOIN mills_profile m ON t.terminal_id=m.terminal_id" + where + " ORDER BY t.transaction_date DESC,t.id DESC LIMIT ? OFFSET ?", args + [size, (page - 1) * size])]
    return render_template("transactions.html", rows=rows, p=p, page=page, pages=(n + size - 1) // size, count=n)


@bp.route("/alerts")
def alerts():
    region = current_region()
    start, end = month_range()
    with conn() as c:
        window = c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
        dup_sql, dup_args = duplicate_sql(window, region, start, end)
        q = f"SELECT d.*,m.mill_name FROM ({dup_sql}) d LEFT JOIN mills_profile m ON m.terminal_id=d.terminal_id ORDER BY d.first_at DESC LIMIT 300"
        rows = [dict(r) for r in c.execute(q, dup_args)]
    return render_template("alerts.html", rows=rows, window=window)


@bp.route("/duplicates")
def duplicates():
    region = current_region()
    start, end = month_range()
    window = request.args.get("window", "")
    with conn() as c:
        if window not in ("day", "5min", "exact"):
            window = c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
        page = max(1, min(int(request.args.get("page", "1")), 100000)) if request.args.get("page", "1").isdigit() else 1
        sort = request.args.get("sort", "recent")
        sort_sql = {"recent": "d.last_at DESC", "oldest": "d.first_at ASC", "copies": "d.copies DESC,d.last_at DESC", "amount": "d.amount_cents DESC,d.last_at DESC"}.get(sort, "d.last_at DESC")
        terminal = request.args.get("terminal", "").strip()
        pan = request.args.get("pan", "").strip()
        date_from = max(start, request.args.get("date_from") or start)
        date_to = min(end, request.args.get("date_to") or end)
        where, args = [], []
        if terminal:
            where.append("d.terminal_id LIKE ?")
            args.append("%" + terminal + "%")
        if pan:
            where.append("d.masked_pan LIKE ?")
            args.append("%" + pan + "%")
        if date_from:
            where.append("substr(d.window_key,1,10)>=?")
            args.append(date_from)
        if date_to:
            where.append("substr(d.window_key,1,10)<=?")
            args.append(date_to)
        dup_sql, dup_args = duplicate_sql(window, region, start, end)
        base = f"SELECT d.*,m.mill_name,m.region FROM ({dup_sql}) d JOIN mills_profile m ON m.terminal_id=d.terminal_id"
        if where:
            base += " WHERE " + " AND ".join(where)
        groups = [dict(r) for r in c.execute(base + " ORDER BY " + sort_sql + " LIMIT 20 OFFSET ?", dup_args + args + [(page - 1) * 20])]
        bucket = duplicate_bucket(window)
        for g in groups:
            tx = c.execute(
                "SELECT t.id,t.transaction_date,t.transaction_status,t.refnum,t.msgtype,t.upload_batch_id,t.source_row "
                f"FROM mill_transactions t WHERE t.terminal_id=? AND t.masked_pan=? AND t.amount_cents=? AND {bucket}=? "
                "AND t.transaction_day BETWEEN ? AND ? ORDER BY t.transaction_date,t.id",
                (g["terminal_id"], g["masked_pan"], g["amount_cents"], g["window_key"], start, end),
            ).fetchall()
            g["transactions"] = [dict(r) for r in tx]
    return render_template("duplicates.html", groups=groups, page=page, has_next=len(groups) == 20, window=window, sort=sort, terminal=terminal, pan=pan, date_from=date_from, date_to=date_to)


@bp.route("/settings", methods=["POST"])
def settings():
    if not can("mills_settings"):
        return deny()
    window = request.form.get("window", "day")
    if window not in ("day", "exact", "5min"):
        return jsonify({"error": "invalid window"}), 400
    with conn() as c:
        c.execute("UPDATE mills_settings SET value=? WHERE key='duplicate_window'", (window,))
    flash("تم تحديث إعداد التنبيهات", "ok")
    return redirect(url_for_alerts())


def url_for_alerts():
    from flask import url_for
    return url_for("analytics.alerts")
