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
    # Hide zero-payment months so the comparison table only shows active months
    return [
        r for r in rows
        if r["cents"] > 0 or r["n"] > 0 or (r["full"] and (r["full"]["cents"] > 0 or r["full"]["n"] > 0))
    ]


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


def psp_mill_payments(c, start: str, end: str, region: str) -> tuple[list[dict], dict]:
    """Summarize PSP transactions matching `mill`/`مطحن` OR manually linked to a mill.

    Includes matching/linked mill merchants in the selected region even when they
    have 0 PSP transactions during the period, populating their PSP TID from
    `mch_merchant_keys` when available.
    """
    from smart.domain.merchants.rules import is_mill_name, normalize_gov_key, summarize_mill_payments
    from smart.infrastructure.db.mill_merchant_link_repo import links_by_merchant

    tables = {
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('mch_transactions','mch_merchants','mch_merchant_keys')"
        ).fetchall()
    }
    if "mch_transactions" not in tables or "mch_merchants" not in tables:
        return [], {"count": 0, "tx_count": 0, "total_amount": 0.0}

    linked_map = links_by_merchant(c)
    linked_ids = sorted(linked_map.keys())
    linked_regions: dict[int, set[str]] = {
        mid: {normalize_gov_key(lm["region"]) for lm in lms if lm.get("region")}
        for mid, lms in linked_map.items()
    }

    m_name_cond = (
        "lower(COALESCE(name_ar,'')) LIKE '%mill%' "
        "OR lower(COALESCE(name_en,'')) LIKE '%mill%' "
        "OR COALESCE(name_ar,'') LIKE '%مطحن%' "
        "OR COALESCE(name_en,'') LIKE '%مطحن%'"
    )
    m_args: list = []
    if linked_ids:
        placeholders = ",".join("?" for _ in linked_ids)
        m_where = f"({m_name_cond} OR id IN ({placeholders}))"
        m_args.extend(linked_ids)
    else:
        m_where = f"({m_name_cond})"

    merchant_rows = c.execute(
        f"""
        SELECT id AS merchant_id, name_ar, name_en,
               COALESCE(NULLIF(name_ar,''), NULLIF(name_en,'')) AS name,
               COALESCE(governorate, '') AS gov
        FROM mch_merchants
        WHERE {m_where}
        """,
        m_args,
    ).fetchall()

    # Load PSP TIDs from mch_merchant_keys so 0-tx merchants still display their SM* TID
    psp_tids_by_mid: dict[int, str] = {}
    if "mch_merchant_keys" in tables and merchant_rows:
        mids = [int(r["merchant_id"]) for r in merchant_rows]
        placeholders = ",".join("?" for _ in mids)
        for kr in c.execute(
            f"SELECT merchant_id, tid FROM mch_merchant_keys "
            f"WHERE key_type='PSP' AND tid IS NOT NULL AND trim(tid)<>'' "
            f"AND merchant_id IN ({placeholders}) ORDER BY tid",
            mids,
        ).fetchall():
            kmid = int(kr["merchant_id"])
            prev = psp_tids_by_mid.get(kmid, "")
            tid = str(kr["tid"]).strip().upper()
            psp_tids_by_mid[kmid] = f"{prev}, {tid}" if prev and tid not in prev.split(", ") else (prev or tid)

    name_cond = (
        "lower(COALESCE(m.name_ar,'')) LIKE '%mill%' "
        "OR lower(COALESCE(m.name_en,'')) LIKE '%mill%' "
        "OR COALESCE(m.name_ar,'') LIKE '%مطحن%' "
        "OR COALESCE(m.name_en,'') LIKE '%مطحن%' "
        "OR lower(COALESCE(t.acceptor_name,'')) LIKE '%mill%' "
        "OR COALESCE(t.acceptor_name,'') LIKE '%مطحن%'"
    )
    args: list = [start, end]
    if linked_ids:
        placeholders = ",".join("?" for _ in linked_ids)
        match_clause = f"({name_cond} OR t.merchant_id IN ({placeholders}))"
        args.extend(linked_ids)
    else:
        match_clause = f"({name_cond})"

    raw_rows = c.execute(
        f"""
        SELECT
            t.merchant_id,
            COALESCE(NULLIF(m.name_ar,''), NULLIF(m.name_en,''), NULLIF(t.acceptor_name,''), t.termid) AS name,
            m.name_ar,
            m.name_en,
            t.acceptor_name,
            t.termid,
            COALESCE(NULLIF(m.governorate,''), NULLIF(t.gov,''), '') AS gov,
            t.op_type,
            COUNT(*) AS tx_count,
            COALESCE(SUM(t.amount), 0) AS total_amount
        FROM mch_transactions t
        LEFT JOIN mch_merchants m ON m.id = t.merchant_id
        WHERE t.op_type = 'PSP'
          AND t.local_date BETWEEN ? AND ?
          AND {match_clause}
        GROUP BY t.merchant_id, t.termid, m.name_ar, m.name_en, t.acceptor_name, m.governorate, t.gov, t.op_type
        """,
        args,
    ).fetchall()

    target_gov = "" if (not region or region == "الكل") else normalize_gov_key(region)
    filtered: list[dict] = []

    for mrow in merchant_rows:
        mid = int(mrow["merchant_id"])
        is_linked = mid in linked_map
        matches_name = is_mill_name(mrow["name_ar"], mrow["name_en"])
        if not matches_name and not is_linked:
            continue
        if target_gov:
            gov_match = matches_name and normalize_gov_key(mrow["gov"]) == target_gov
            link_match = is_linked and target_gov in linked_regions.get(mid, set())
            if not gov_match and not link_match:
                continue
        filtered.append(
            {
                "merchant_id": mid,
                "name": mrow["name"],
                "termid": psp_tids_by_mid.get(mid, ""),
                "gov": mrow["gov"],
                "op_type": "PSP",
                "tx_count": 0,
                "total_amount": 0.0,
            }
        )

    for row in raw_rows:
        mid = row["merchant_id"]
        is_linked = mid is not None and int(mid) in linked_map
        matches_name = is_mill_name(row["name_ar"], row["name_en"], row["acceptor_name"])
        if not matches_name and not is_linked:
            continue
        if target_gov:
            gov_match = matches_name and normalize_gov_key(row["gov"]) == target_gov
            link_match = is_linked and target_gov in linked_regions.get(int(mid), set())
            if not gov_match and not link_match:
                continue
        filtered.append(dict(row))

    out, totals = summarize_mill_payments(filtered)
    for item in out:
        mid = item["merchant_id"]
        lms = linked_map.get(mid, []) if mid is not None else []
        item["linked_mills"] = lms
        item["linked_terminals"] = ", ".join(sorted({lm["terminal_id"] for lm in lms}))
        item["is_manual_link"] = bool(lms)
    return out, totals
