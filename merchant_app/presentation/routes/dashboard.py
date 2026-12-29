import calendar
import datetime as dt
import re
from flask import Blueprint, redirect, render_template, request, session

from merchant_app.infrastructure.db import get_db
from merchant_app.presentation.context import cur_gov, cur_month, period, pwhere, safe_next
from merchant_app.presentation.exporters import xlsx_response
from smart.domain.merchants.rules import is_mill_name, normalize_gov_key, summarize_mill_payments
from smart.infrastructure.db.mill_merchant_link_repo import links_by_merchant, links_by_terminal


def resolve_mill_sales_range(db, d1: str, d2: str, gov: str = "") -> tuple[str, str]:
    """Resolve the active date range for `مبيعات كل مطحن خلال الشهر` to match the Mills app.

    When no explicit `from`/`to` or month is chosen on the Merchant dashboard,
    default to the latest month containing `mill_transactions` (matching the
    Mills dashboard's monthly view instead of summing all-time history).
    """
    if d1 or d2:
        return d1, d2
    has_tx = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mill_transactions'"
    ).fetchone()
    if not has_tx:
        return "", ""
    has_profile = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mills_profile'"
    ).fetchone()
    latest = None
    if has_profile and gov:
        target = normalize_gov_key(gov)
        tids = [
            str(r[0]).strip().upper()
            for r in db.execute("SELECT terminal_id, region FROM mills_profile").fetchall()
            if normalize_gov_key(r[1]) == target
        ]
        if tids:
            placeholders = ",".join("?" for _ in tids)
            latest = db.execute(
                f"SELECT MAX(transaction_day) FROM mill_transactions "
                f"WHERE transaction_status='Success' AND terminal_id IN ({placeholders})",
                tids,
            ).fetchone()[0]
    if not latest:
        latest = db.execute(
            "SELECT MAX(transaction_day) FROM mill_transactions WHERE transaction_status='Success'"
        ).fetchone()[0]
    if latest and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(latest)):
        ym = str(latest)[:7]
        return f"{ym}-01", str(latest)
    today = dt.date.today()
    return today.strftime("%Y-%m-01"), today.isoformat()


def query_mill_sales(db, d1: str, d2: str, gov: str) -> tuple[list[dict], dict]:
    """Return mill sales from `mills_profile` / `mill_transactions` for the chosen governorate.

    Includes all mills in `gov` (or linked to a merchant in `gov`), even with 0
    transactions, plus their linked merchants.
    """
    tables = {
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('mills_profile','mill_transactions')"
        ).fetchall()
    }
    if "mills_profile" not in tables:
        return [], {"operations": 0, "sales_cents": 0}

    has_tx = "mill_transactions" in tables
    target_gov = normalize_gov_key(gov) if gov else ""
    linked_by_term = links_by_terminal(db)

    all_profiles = [
        dict(r)
        for r in db.execute(
            "SELECT terminal_id, mill_name, COALESCE(region,'') AS region "
            "FROM mills_profile ORDER BY region, mill_name, terminal_id"
        ).fetchall()
    ]

    selected: list[dict] = []
    for p in all_profiles:
        tid = str(p["terminal_id"]).strip().upper()
        lms = linked_by_term.get(tid, [])
        if target_gov:
            reg_match = normalize_gov_key(p["region"]) == target_gov
            link_match = any(normalize_gov_key(lm.get("governorate")) == target_gov for lm in lms)
            if not reg_match and not link_match:
                continue
        p["terminal_id"] = tid
        p["linked_merchants"] = lms
        selected.append(p)

    if not selected:
        return [], {"operations": 0, "sales_cents": 0}

    stats: dict[str, dict] = {}
    if has_tx:
        tids = [p["terminal_id"] for p in selected]
        placeholders = ",".join("?" for _ in tids)
        where = [f"terminal_id IN ({placeholders})", "transaction_status='Success'"]
        args: list[str] = list(tids)
        if d1:
            where.append("transaction_day >= ?")
            args.append(d1)
        if d2:
            where.append("transaction_day <= ?")
            args.append(d2)
        for r in db.execute(
            f"SELECT terminal_id, COUNT(*) AS operations, "
            f"COALESCE(SUM(amount_cents),0) AS sales_cents, "
            f"MAX(transaction_day) AS last_day "
            f"FROM mill_transactions WHERE {' AND '.join(where)} GROUP BY terminal_id",
            args,
        ).fetchall():
            stats[str(r["terminal_id"]).strip().upper()] = dict(r)

    rows: list[dict] = []
    for p in selected:
        st = stats.get(p["terminal_id"])
        rows.append(
            {
                "terminal_id": p["terminal_id"],
                "mill_name": p["mill_name"],
                "region": p["region"],
                "linked_merchants": p["linked_merchants"],
                "operations": int(st["operations"]) if st else 0,
                "sales_cents": int(st["sales_cents"]) if st else 0,
                "last_day": st["last_day"] if st else "",
            }
        )
    rows.sort(key=lambda x: (-x["sales_cents"], -x["operations"], x["mill_name"], x["terminal_id"]))
    summary = {
        "operations": sum(x["operations"] for x in rows),
        "sales_cents": sum(x["sales_cents"] for x in rows),
    }
    return rows, summary


def query_month_comparison(db, d1: str, d2: str, gov: str, n: int = 6) -> tuple[list[dict], int]:
    """Compare merchant transactions across the last `n` months over the same day range (1..dday)."""
    ref_date = ""
    if d2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d2):
        ref_date = d2
    elif d1 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d1):
        ref_date = d1
    else:
        gw, ga = (" WHERE gov=?", [gov]) if gov else ("", [])
        latest = db.execute(f"SELECT MAX(local_date) FROM mch_transactions{gw}", ga).fetchone()[0]
        if latest and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(latest)):
            ref_date = str(latest)
        else:
            ref_date = dt.date.today().isoformat()

    y, m = int(ref_date[:4]), int(ref_date[5:7])
    last_ref = calendar.monthrange(y, m)[1]
    dday = min(int(ref_date[8:10]), last_ref)

    # If the reference date is in the current month or user picked a full month range via `cur_month`,
    # cap `dday` at the latest available tx day in that month so same-period comparison is fair.
    if not request.args.get("to"):
        gw, ga = (" AND gov=?", [gov]) if gov else ("", [])
        ym_start = f"{y}-{m:02d}-01"
        ym_end = f"{y}-{m:02d}-{last_ref:02d}"
        latest_in_m = db.execute(
            f"SELECT MAX(local_date) FROM mch_transactions WHERE local_date BETWEEN ? AND ?{gw}",
            [ym_start, ym_end] + ga,
        ).fetchone()[0]
        if latest_in_m and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(latest_in_m)):
            dday = min(int(str(latest_in_m)[8:10]), last_ref)

    gf = " AND gov=?" if gov else ""
    ga = [gov] if gov else []

    def _q(a: str, b: str) -> dict:
        row = db.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(amount), 0) amount, "
            "COUNT(DISTINCT merchant_id) merchants, "
            "COUNT(DISTINCT termid) terms, "
            "SUM(CASE WHEN op_type='CICO' THEN 1 ELSE 0 END) cico, "
            "SUM(CASE WHEN op_type='PSP' THEN 1 ELSE 0 END) psp "
            f"FROM mch_transactions WHERE local_date BETWEEN ? AND ?{gf}",
            [a, b] + ga,
        ).fetchone()
        return {
            "n": int(row["n"] or 0),
            "amount": round(float(row["amount"] or 0.0), 2),
            "merchants": int(row["merchants"] or 0),
            "terms": int(row["terms"] or 0),
            "cico": int(row["cico"] or 0),
            "psp": int(row["psp"] or 0),
        }

    rows: list[dict] = []
    for k in range(n):
        yy, mm = y, m - k
        while mm <= 0:
            mm += 12
            yy -= 1
        last = calendar.monthrange(yy, mm)[1]
        a = f"{yy}-{mm:02d}-01"
        b = f"{yy}-{mm:02d}-{min(dday, last):02d}"
        item = _q(a, b)
        item.update(month=f"{yy}-{mm:02d}", start=a, end=b)
        item["full"] = None if k == 0 else (item if min(dday, last) >= last else _q(a, f"{yy}-{mm:02d}-{last:02d}"))
        rows.append(item)

    cur_amt = rows[0]["amount"]
    for item in rows:
        item["pct"] = (
            None
            if item is rows[0] or not item["amount"]
            else round(100.0 * (cur_amt - item["amount"]) / item["amount"], 1)
        )
    # Hide zero-payment months so the comparison table only shows active months
    rows = [
        item for item in rows
        if item["amount"] > 0 or item["n"] > 0 or (item["full"] and (item["full"]["amount"] > 0 or item["full"]["n"] > 0))
    ]
    return rows, dday


def query_mill_payments(db, d1: str, d2: str, gov: str) -> tuple[list[dict], dict]:
    """Return ALL mill or manually-linked merchants in `gov` (even with 0 tx) merged with period transactions."""
    target_gov = normalize_gov_key(gov) if gov else ""
    linked_map = links_by_merchant(db)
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
    m_args: list[int] = []
    if linked_ids:
        placeholders = ",".join("?" for _ in linked_ids)
        m_where = f"({m_name_cond} OR id IN ({placeholders}))"
        m_args.extend(linked_ids)
    else:
        m_where = f"({m_name_cond})"

    merchant_rows = db.execute(
        f"""
        SELECT id AS merchant_id, name_ar, name_en,
               COALESCE(NULLIF(name_ar,''), NULLIF(name_en,'')) AS name,
               COALESCE(governorate, '') AS gov
        FROM mch_merchants
        WHERE {m_where}
        """,
        m_args,
    ).fetchall()

    t_name_cond = (
        "lower(COALESCE(m.name_ar,'')) LIKE '%mill%' "
        "OR lower(COALESCE(m.name_en,'')) LIKE '%mill%' "
        "OR COALESCE(m.name_ar,'') LIKE '%مطحن%' "
        "OR COALESCE(m.name_en,'') LIKE '%مطحن%' "
        "OR lower(COALESCE(t.acceptor_name,'')) LIKE '%mill%' "
        "OR COALESCE(t.acceptor_name,'') LIKE '%مطحن%'"
    )
    tx_args: list = []
    if linked_ids:
        placeholders = ",".join("?" for _ in linked_ids)
        tx_where = [f"({t_name_cond} OR t.merchant_id IN ({placeholders}))"]
        tx_args.extend(linked_ids)
    else:
        tx_where = [f"({t_name_cond})"]
    if d1:
        tx_where.append("t.local_date >= ?")
        tx_args.append(d1)
    if d2:
        tx_where.append("t.local_date <= ?")
        tx_args.append(d2)

    raw_tx_rows = db.execute(
        "SELECT t.merchant_id, "
        "COALESCE(NULLIF(m.name_ar,''), NULLIF(m.name_en,''), NULLIF(t.acceptor_name,''), t.termid) AS name, "
        "m.name_ar, m.name_en, t.acceptor_name, t.termid, "
        "COALESCE(NULLIF(m.governorate,''), NULLIF(t.gov,''), '') AS gov, "
        "t.op_type, COUNT(*) AS tx_count, COALESCE(SUM(t.amount), 0) AS total_amount "
        "FROM mch_transactions t LEFT JOIN mch_merchants m ON m.id = t.merchant_id "
        "WHERE " + " AND ".join(tx_where) + " "
        "GROUP BY t.merchant_id, t.termid, m.name_ar, m.name_en, t.acceptor_name, m.governorate, t.gov, t.op_type",
        tx_args,
    ).fetchall()

    combined: list[dict] = []
    for mrow in merchant_rows:
        mid = int(mrow["merchant_id"])
        is_linked = mid in linked_map
        matches_name = is_mill_name(mrow["name_ar"], mrow["name_en"])
        if not matches_name and not is_linked:
            continue
        if target_gov:
            gov_match = normalize_gov_key(mrow["gov"]) == target_gov
            link_match = is_linked and target_gov in linked_regions.get(mid, set())
            if not gov_match and not link_match:
                continue
        combined.append(
            {
                "merchant_id": mid,
                "name": mrow["name"],
                "termid": "",
                "gov": mrow["gov"],
                "op_type": "",
                "tx_count": 0,
                "total_amount": 0.0,
            }
        )

    for trow in raw_tx_rows:
        mid = trow["merchant_id"]
        is_linked = mid is not None and int(mid) in linked_map
        matches_name = is_mill_name(trow["name_ar"], trow["name_en"], trow["acceptor_name"])
        if not matches_name and not is_linked:
            continue
        if target_gov:
            gov_match = normalize_gov_key(trow["gov"]) == target_gov
            link_match = is_linked and target_gov in linked_regions.get(int(mid), set())
            if not gov_match and not link_match:
                continue
        combined.append(
            {
                "merchant_id": mid,
                "name": trow["name"],
                "termid": trow["termid"],
                "gov": trow["gov"],
                "op_type": trow["op_type"],
                "tx_count": trow["tx_count"],
                "total_amount": trow["total_amount"],
            }
        )

    out, totals = summarize_mill_payments(combined)
    for item in out:
        mid = item["merchant_id"]
        lms = linked_map.get(mid, []) if mid is not None else []
        item["linked_mills"] = lms
        item["linked_terminals"] = ", ".join(sorted({lm["terminal_id"] for lm in lms}))
        item["is_manual_link"] = bool(lms)
    return out, totals

bp = Blueprint("dashboard", __name__)


@bp.route("/set-filters")
def set_filters():
    for key in ("gov", "month"):
        v = request.args.get(key, "")
        if v:
            session[key] = v
        else:
            session.pop(key, None)
    return redirect(safe_next(request.args.get("next", "/")))


@bp.route("/set-gov")
def set_gov():
    g_ = request.args.get("gov", "")
    if g_:
        session["gov"] = g_
    else:
        session.pop("gov", None)
    return redirect(safe_next(request.args.get("next", "/")))


@bp.route("/")
def dashboard():
    db = get_db()
    d1, d2 = period()
    q1 = lambda sql, a=(): db.execute(sql, a).fetchone()[0]
    k = {}
    gv = cur_gov()
    mon = cur_month()
    mgw, mga = "", []
    if gv:
        mgw += " AND governorate=?"
        mga.append(gv)
    if mon:
        mgw += " AND substr(created_at,1,7)=?"
        mga.append(mon)
    sub = "(SELECT id FROM mch_merchants WHERE 1=1" + mgw + ")"
    k["merchants"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE 1=1" + mgw, mga)
    k["requested"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE has_request=1" + mgw, mga)
    k["responded"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE merchant_id IN {sub}", mga)
    k["resp_cico"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE key_type='CICO' AND merchant_id IN {sub}", mga)
    k["resp_psp"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE key_type='PSP' AND merchant_id IN {sub}", mga)
    k["pending"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE has_request=1 AND rejected=0 AND id NOT IN (SELECT merchant_id FROM mch_merchant_keys)" + mgw, mga)
    k["rejected"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE rejected=1" + mgw, mga)
    k["noreq"] = q1("SELECT COUNT(*) FROM mch_merchants WHERE has_request=0" + mgw, mga)

    w, a = pwhere("t")
    k["tx"] = q1(f"SELECT COUNT(*) FROM mch_transactions t{w}", a)
    k["amount"] = q1(f"SELECT COALESCE(SUM(amount),0) FROM mch_transactions t{w}", a)
    w2, a2 = pwhere("t", ["t.merchant_id IS NOT NULL"])
    k["active"] = q1(f"SELECT COUNT(DISTINCT merchant_id) FROM mch_transactions t{w2}", a2)
    act = {r[0]: r[1] for r in db.execute(f"SELECT op_type,COUNT(DISTINCT merchant_id) FROM mch_transactions t{w2} GROUP BY op_type", a2)}
    k["active_cico"], k["active_psp"] = act.get("CICO", 0), act.get("PSP", 0)
    w3, a3 = pwhere("t", ["t.merchant_id IS NULL"])
    k["unl_tx"] = q1(f"SELECT COUNT(*) FROM mch_transactions t{w3}", a3)
    k["unl_terms"] = q1(f"SELECT COUNT(DISTINCT termid) FROM mch_transactions t{w3}", a3)

    bytype = db.execute(
        f"SELECT op_type, service_type, COUNT(*) c, COALESCE(SUM(amount),0) s, "
        "COALESCE(AVG(amount),0) av, COUNT(DISTINCT merchant_id) merchants, COUNT(DISTINCT termid) terms "
        f"FROM mch_transactions t{w} GROUP BY op_type, service_type ORDER BY op_type, service_type",
        a,
    ).fetchall()
    daily = db.execute(
        f"SELECT local_date d, COUNT(*) c, COALESCE(SUM(amount),0) s, "
        "SUM(CASE WHEN op_type='CICO' THEN 1 ELSE 0 END) cico, SUM(CASE WHEN op_type='PSP' THEN 1 ELSE 0 END) psp "
        f"FROM mch_transactions t{w} GROUP BY local_date ORDER BY local_date DESC LIMIT 31",
        a,
    ).fetchall()
    mx = max([r["c"] for r in daily] or [1])
    top = db.execute(
        f"SELECT m.id,m.name_ar,m.name_en,m.governorate,m.phone, COUNT(*) c, SUM(t.amount) s, "
        "GROUP_CONCAT(DISTINCT t.op_type) types FROM mch_transactions t JOIN mch_merchants m ON m.id=t.merchant_id "
        f"{w2} GROUP BY m.id ORDER BY c DESC LIMIT 15",
        a2,
    ).fetchall()
    govs = db.execute(
        f"SELECT COALESCE(NULLIF(m.governorate,''),'غير محدد') g, COUNT(DISTINCT m.id) merchants, "
        f"COUNT(*) c, SUM(t.amount) s FROM mch_transactions t JOIN mch_merchants m ON m.id=t.merchant_id {w2} GROUP BY g ORDER BY c DESC LIMIT 15",
        a2,
    ).fetchall()
    unl = db.execute(
        f"SELECT termid, entityid, MAX(acceptor_name) nm, MAX(address1) addr, MAX(op_type) op, "
        f"COUNT(*) c, SUM(amount) s FROM mch_transactions t{w3} GROUP BY termid, entityid ORDER BY c DESC LIMIT 10",
        a3,
    ).fetchall()

    mill_rows, mill_summary = query_mill_payments(db, d1, d2, gv)
    sales_d1, sales_d2 = resolve_mill_sales_range(db, d1, d2, gv)
    mill_sales_rows, mill_sales_summary = query_mill_sales(db, sales_d1, sales_d2, gv)
    month_cmp, cmp_dday = query_month_comparison(db, d1, d2, gv)

    export_kind = request.args.get("export", "")
    if export_kind == "mills":
        return xlsx_response(
            {
                "مبيعات المطاحن": (
                    ["الاسم القانوني للمطحن", "رقم الجهاز", "المحافظة", "التاجر المرتبط", "عدد العمليات", "إجمالي المبيعات (جنيه)", "آخر حركة"],
                    [
                        (
                            r["mill_name"],
                            r["terminal_id"],
                            r["region"],
                            " / ".join(lm["name"] for lm in r["linked_merchants"]),
                            r["operations"],
                            round(r["sales_cents"] / 100.0, 2),
                            r["last_day"],
                        )
                        for r in mill_sales_rows
                    ]
                    + [(f"إجمالي المحافظة ({len(mill_sales_rows)} مطحن)", "", "", "", mill_sales_summary["operations"], round(mill_sales_summary["sales_cents"] / 100.0, 2), "")],
                ),
                "مدفوعات المطاحن": (
                    ["المطحن / التاجر", "المطحن المرتبط", "TID", "المحافظة", "النوع", "عدد العمليات", "إجمالي المبلغ (جنيه)"],
                    [
                        (r["name"], r["linked_terminals"], r["termid"], r["gov"], r["types"], r["tx_count"], r["total_amount"])
                        for r in mill_rows
                    ]
                    + [(f"الإجمالي الكلي ({mill_summary['count']} مطحن)", "", "", "", "", mill_summary["tx_count"], mill_summary["total_amount"])],
                ),
            },
            "mills_payments.xlsx",
        )

    if export_kind:
        d1x, d2x = period()
        summary = [
            ("المحافظة", cur_gov() or "الكل"), ("الشهر", cur_month() or "الكل"), ("من", d1x), ("إلى", d2x),
            ("إجمالي التجار المسجلين", k["merchants"]), ("منهم بطلب", k["requested"]),
            ("التجار الذين تم الرد عليهم", k["responded"]), ("  CICO", k["resp_cico"]), ("  PSP", k["resp_psp"]),
            ("بانتظار الرد", k["pending"]), ("تم رفض الطلب", k["rejected"]), ("ردود بدون طلب", k["noreq"]),
            ("العملاء النشطين (لهم عمليات)", k["active"]), ("  CICO", k["active_cico"]), ("  PSP", k["active_psp"]),
            ("عدد العمليات", k["tx"]), ("إجمالي المبالغ", k["amount"]),
            ("عمليات غير مربوطة", k["unl_tx"]), ("طرفيات غير مربوطة", k["unl_terms"]),
        ]
        return xlsx_response(
            {
                "ملخص": (["البند", "القيمة"], summary),
                "حسب النوع": (["النوع", "الخدمة", "عدد العمليات", "إجمالي المبلغ", "متوسط العملية", "تجار نشطين", "طرفيات"],
                              [(r["op_type"], r["service_type"], r["c"], r["s"], r["av"], r["merchants"], r["terms"]) for r in bytype]),
                "يومي": (["التاريخ", "العمليات", "CICO", "PSP", "المبلغ"], [(r["d"], r["c"], r["cico"], r["psp"], r["s"]) for r in daily]),
                "أعلى التجار": (["التاجر", "المحافظة", "الهاتف", "النوع", "العمليات", "المبلغ"],
                                [(r["name_ar"] or r["name_en"], r["governorate"], r["phone"], r["types"], r["c"], r["s"]) for r in top]),
                "المحافظات": (["المحافظة", "تجار", "العمليات", "المبلغ"], [(r["g"], r["merchants"], r["c"], r["s"]) for r in govs]),
                "غير مربوطة": (["TID", "MID", "النوع", "الاسم", "العنوان", "العمليات", "المبلغ"],
                               [(r["termid"], r["entityid"], r["op"], r["nm"], r["addr"], r["c"], r["s"]) for r in unl]),
                "مقارنة الشهور": (
                    ["الشهر", "من", "إلى", "العمليات", "CICO", "PSP", "المبيعات (جنيه)", "نسبة التغير %", "التجار النشطين", "الأطراف النشطة", "الشهر كاملًا: المبيعات", "الشهر كاملًا: التجار"],
                    [
                        (
                            r["month"], r["start"], r["end"], r["n"], r["cico"], r["psp"], r["amount"],
                            r["pct"], r["merchants"], r["terms"],
                            (r["full"]["amount"] if r["full"] else None),
                            (r["full"]["merchants"] if r["full"] else None),
                        )
                        for r in month_cmp
                    ],
                ),
                "مبيعات المطاحن": (
                    ["الاسم القانوني للمطحن", "رقم الجهاز", "المحافظة", "التاجر المرتبط", "عدد العمليات", "إجمالي المبيعات (جنيه)", "آخر حركة"],
                    [
                        (
                            r["mill_name"],
                            r["terminal_id"],
                            r["region"],
                            " / ".join(lm["name"] for lm in r["linked_merchants"]),
                            r["operations"],
                            round(r["sales_cents"] / 100.0, 2),
                            r["last_day"],
                        )
                        for r in mill_sales_rows
                    ]
                    + [(f"إجمالي المحافظة ({len(mill_sales_rows)} مطحن)", "", "", "", mill_sales_summary["operations"], round(mill_sales_summary["sales_cents"] / 100.0, 2), "")],
                ),
                "مدفوعات المطاحن": (
                    ["المطحن / التاجر", "المطحن المرتبط", "TID", "المحافظة", "النوع", "العمليات", "المبلغ"],
                    [(r["name"], r["linked_terminals"], r["termid"], r["gov"], r["types"], r["tx_count"], r["total_amount"]) for r in mill_rows]
                    + [("الإجمالي الكلي", "", "", "", "", mill_summary["tx_count"], mill_summary["total_amount"])],
                ),
            },
            "dashboard.xlsx",
        )
    return render_template(
        "dashboard.html",
        k=k, bytype=bytype, daily=daily, mx=mx, top=top, govs=govs, unl=unl,
        mill_rows=mill_rows, mill_summary=mill_summary,
        mill_sales_rows=mill_sales_rows, mill_sales_summary=mill_sales_summary,
        sales_d1=sales_d1, sales_d2=sales_d2,
        month_cmp=month_cmp, cmp_dday=cmp_dday,
        d1=d1, d2=d2,
    )
