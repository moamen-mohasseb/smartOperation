from flask import Blueprint, redirect, render_template, request, session

from merchant_app.infrastructure.db import get_db
from merchant_app.presentation.context import cur_gov, cur_month, period, pwhere, safe_next
from merchant_app.presentation.exporters import xlsx_response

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

    if request.args.get("export"):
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
            },
            "dashboard.xlsx",
        )
    return render_template("dashboard.html", k=k, bytype=bytype, daily=daily, mx=mx, top=top, govs=govs, unl=unl, d1=d1, d2=d2)
