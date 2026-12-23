import calendar
from decimal import Decimal, InvalidOperation
from mills_app.infrastructure.db import conn


def money(v) -> int:
    try:
        return int((Decimal(str(v).replace(",", "").strip()) * 100).quantize(Decimal("1")))
    except (InvalidOperation, TypeError):
        raise ValueError("مبلغ غير صالح")


def append_where(where: str, fragment: str) -> str:
    if not fragment:
        return where
    return where + (" AND " if where else " WHERE ") + fragment


def conditions(p: dict, alias: str = "t"):
    w, a = [], []
    for k, col, op in [
        ("date_from", "transaction_day", ">="),
        ("date_to", "transaction_day", "<="),
        ("status", "transaction_status", "="),
    ]:
        if p.get(k):
            w.append(f"{alias}.{col} {op} ?")
            a.append(p[k])
    if p.get("terminal"):
        w.append(f"{alias}.terminal_id LIKE ?")
        a.append("%" + p["terminal"] + "%")
    if p.get("pan"):
        w.append(f"{alias}.masked_pan LIKE ?")
        a.append("%" + p["pan"] + "%")
    if p.get("search"):
        w.append("(m.mill_name LIKE ? OR m.region LIKE ? OR t.refnum LIKE ?)")
        a.extend(["%" + p["search"] + "%"] * 3)
    for k, op in [("amount_min", ">="), ("amount_max", "<=")]:
        if p.get(k):
            w.append(f"{alias}.amount_cents {op} ?")
            a.append(money(p[k]))
    return (" WHERE " + " AND ".join(w) if w else ""), a


def duplicate_bucket(window: str) -> str:
    return {
        "day": "t.transaction_day",
        "exact": "t.transaction_date",
        "5min": "substr(t.transaction_date,1,14) || printf('%02d', (CAST(substr(t.transaction_date,15,2) AS INTEGER)/5)*5)",
    }.get(window, "t.transaction_day")


def duplicate_sql(window: str, region: str | None, start: str, end: str):
    bucket = duplicate_bucket(window)
    region_clause = ""
    params = [start, end]
    if region and region != "الكل":
        region_clause = " AND m.region=?"
        params.append(region)
    sql = (
        f"SELECT t.terminal_id,t.masked_pan,{bucket} AS window_key,t.amount_cents,"
        f"COUNT(*) AS copies,MIN(t.transaction_date) AS first_at,MAX(t.transaction_date) AS last_at "
        f"FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id "
        f"WHERE t.transaction_day BETWEEN ? AND ?{region_clause} "
        f"GROUP BY t.terminal_id,t.masked_pan,window_key,t.amount_cents HAVING COUNT(*)>1"
    )
    return sql, params


def cards_analytics(c, start: str, end: str, region: str):
    rfilter = "" if region == "الكل" else "AND m.region=?"
    arg = [start, end] + ([] if region == "الكل" else [region])
    first_cte = (
        "WITH first_seen AS ("
        "  SELECT masked_pan, MIN(transaction_day) first_day "
        "  FROM mill_transactions WHERE transaction_status='Success' AND masked_pan<>'' "
        "  GROUP BY masked_pan"
        "), daily_cards AS ("
        "  SELECT t.transaction_day day, t.masked_pan pan, f.first_day first_day "
        "  FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id "
        "  JOIN first_seen f ON f.masked_pan=t.masked_pan "
        "  WHERE t.transaction_status='Success' AND t.masked_pan<>'' "
        f"    AND t.transaction_day BETWEEN ? AND ? {rfilter} "
        "  GROUP BY t.transaction_day,t.masked_pan"
        ") "
    )
    rows = [
        dict(x)
        for x in c.execute(
            first_cte
            + "SELECT day,COUNT(*) unique_cards, SUM(CASE WHEN day=first_day THEN 1 ELSE 0 END) first_use_cards "
            + "FROM daily_cards GROUP BY day ORDER BY day",
            arg,
        )
    ]
    monthly = c.execute(
        first_cte
        + "SELECT COUNT(DISTINCT pan) cards_in_month, "
        + "COUNT(DISTINCT CASE WHEN first_day BETWEEN ? AND ? THEN pan END) new_cards FROM daily_cards",
        arg + [start, end],
    ).fetchone()
    return rows, dict(monthly)


def month_comparison(c, region: str, start: str, end: str, n: int = 6):
    y, m = int(start[:4]), int(start[5:7])
    dday = int(end[8:10])
    rf = "" if region == "الكل" else " AND m.region=?"
    ra = [] if region == "الكل" else [region]

    def q(a, b):
        return dict(
            c.execute(
                "SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) cents,"
                "COUNT(DISTINCT CASE WHEN t.masked_pan<>'' THEN t.masked_pan END) cards,"
                "COUNT(DISTINCT t.terminal_id) mills "
                "FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id "
                f"WHERE t.transaction_status='Success' AND t.transaction_day BETWEEN ? AND ?{rf}",
                [a, b] + ra,
            ).fetchone()
        )

    rows = []
    for k in range(n):
        yy, mm = y, m - k
        while mm <= 0:
            mm += 12
            yy -= 1
        last = calendar.monthrange(yy, mm)[1]
        a = f"{yy}-{mm:02d}-01"
        b = f"{yy}-{mm:02d}-{min(dday, last):02d}"
        row = q(a, b)
        row.update(month=f"{yy}-{mm:02d}", start=a, end=b)
        row["full"] = None if k == 0 else (row if min(dday, last) >= last else q(a, f"{yy}-{mm:02d}-{last:02d}"))
        rows.append(row)
    cur = rows[0]["cents"]
    for r in rows:
        r["pct"] = None if r is rows[0] or not r["cents"] else round(100.0 * (cur - r["cents"]) / r["cents"], 1)
    return rows


def province_ranking(c, start: str, end: str):
    return [
        dict(r)
        for r in c.execute(
            "SELECT m.region,COUNT(t.id) operations, COALESCE(SUM(t.amount_cents),0) sales_cents, "
            "COUNT(DISTINCT t.terminal_id) active_mills "
            "FROM mills_profile m LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id "
            "  AND t.transaction_day BETWEEN ? AND ? AND t.transaction_status='Success' "
            "GROUP BY m.region ORDER BY sales_cents DESC, operations DESC, m.region",
            [start, end],
        )
    ]


def get_duplicate_window() -> str:
    with conn() as c:
        return c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
