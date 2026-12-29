import hmac
import json
import secrets
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from merchant_app.domain.normalization import digits, gov_norm, now_str, status_ar
from merchant_app.infrastructure.db import get_db
from merchant_app.infrastructure.repositories.merchant_repository import EDIT_FIELDS, SEARCH_M, relink, upsert_key
from merchant_app.presentation.context import PAGE_SIZE, cur_gov, cur_month, paged, period
from merchant_app.presentation.exporters import xlsx_response
from smart.infrastructure.db.mill_merchant_link_repo import (
    ensure_link_schema,
    link_mill_merchant,
    list_all_mills,
    mills_for_merchant,
    unlink_mill_merchant,
)

bp = Blueprint("merchants", __name__)


@bp.route("/merchants")
def merchants():
    db = get_db()
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "")
    typ = request.args.get("type", "")
    d1, d2 = period()
    a, dsql = {}, ""
    if d1:
        dsql += " AND local_date>=:d1"
        a["d1"] = d1
    if d2:
        dsql += " AND local_date<=:d2"
        a["d2"] = d2
    act = f"SELECT merchant_id FROM mch_transactions WHERE merchant_id IS NOT NULL{dsql}"
    w = []
    if q:
        w.append(SEARCH_M)
        a["q"] = f"%{q}%"
    if cur_gov():
        w.append("m.governorate=:gov")
        a["gov"] = cur_gov()
    if cur_month():
        w.append(f"(substr(m.created_at,1,7)=:mon OR m.id IN ({act}))")
        a["mon"] = cur_month()
    if typ in ("CICO", "PSP"):
        w.append("m.id IN (SELECT merchant_id FROM mch_merchant_keys WHERE key_type=:typ)")
        a["typ"] = typ
    if status == "responded":
        w.append("m.id IN (SELECT merchant_id FROM mch_merchant_keys)")
    if status == "pending":
        w.append("m.has_request=1 AND m.rejected=0 AND m.id NOT IN (SELECT merchant_id FROM mch_merchant_keys)")
    if status == "rejected":
        w.append("m.rejected=1")
    if status == "active":
        w.append(f"m.id IN ({act})")
    if status == "inactive":
        w.append(f"m.id IN (SELECT merchant_id FROM mch_merchant_keys) AND m.id NOT IN ({act})")
    if status == "noreq":
        w.append("m.has_request=0")
    where = (" WHERE " + " AND ".join(w)) if w else ""
    total = db.execute(f"SELECT COUNT(*) FROM mch_merchants m{where}", a).fetchone()[0]
    page, pages, qs = paged(total)
    sql = (
        "SELECT m.*, "
        "(SELECT GROUP_CONCAT(tid,' ') FROM mch_merchant_keys k WHERE k.merchant_id=m.id AND key_type='CICO' AND tid IS NOT NULL) cico_tids, "
        "(SELECT GROUP_CONCAT(tid,' ') FROM mch_merchant_keys k WHERE k.merchant_id=m.id AND key_type='PSP' AND tid IS NOT NULL) psp_tids, "
        "(SELECT COUNT(*) FROM mch_merchant_keys k WHERE k.merchant_id=m.id) nkeys, "
        f"(SELECT COUNT(*) FROM mch_transactions WHERE merchant_id=m.id{dsql}) tx_count, "
        f"(SELECT COALESCE(SUM(amount),0) FROM mch_transactions WHERE merchant_id=m.id{dsql}) tx_sum "
        f"FROM mch_merchants m{where} ORDER BY m.id DESC"
    )
    if request.args.get("export"):
        data = db.execute(sql, a).fetchall()
        return xlsx_response(
            {
                "التجار": (
                    [
                        "#", "التاجر", "الاسم الإنجليزي", "الحالة", "سبب الرفض", "الرقم القومي", "الهاتف", "المحافظة", "النشاط", "الخدمة", "العنوان",
                        "نوع الماكينة", "مسلسل الماكينة", "كود ضامن", "البنك", "IBAN", "TID CICO (H)", "TID PSP (SM)", "كود المطحن (FK)", "عدد العمليات", "إجمالي المبلغ",
                    ],
                    [
                        (
                            m["id"], m["name_ar"], m["name_en"], status_ar(m, m["nkeys"]), m["reject_reason"], m["national_id"], m["phone"],
                            m["governorate"], m["activity"], m["service"], m["address"], m["machine_type"], m["machine_serial"],
                            m["guarantor_code"], m["bank"], m["iban"], m["cico_tids"], m["psp_tids"],
                            (m["mill_terminal_id"] if "mill_terminal_id" in m.keys() else ""),
                            m["tx_count"], m["tx_sum"],
                        )
                        for m in data
                    ],
                )
            },
            "merchants.xlsx",
        )
    rows = db.execute(sql + f" LIMIT {PAGE_SIZE} OFFSET {(page-1)*PAGE_SIZE}", a).fetchall()
    return render_template("merchants.html", rows=rows, total=total, page=page, pages=pages, qs=qs, q=q, status=status, typ=typ)


@bp.route("/merchant/<int:mid>")
def merchant(mid: int):
    db = get_db()
    m = db.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
    if not m:
        abort(404)
    keys = db.execute("SELECT * FROM mch_merchant_keys WHERE merchant_id=? ORDER BY key_type, id", (mid,)).fetchall()
    d1, d2 = period()
    dsql, pa = "", [mid]
    if d1:
        dsql += " AND local_date>=?"
        pa.append(d1)
    if d2:
        dsql += " AND local_date<=?"
        pa.append(d2)
    stats = db.execute(
        f"SELECT op_type, service_type, COUNT(*) c, SUM(amount) s, MIN(local_date) d1, MAX(local_date) d2 "
        f"FROM mch_transactions WHERE merchant_id=?{dsql} GROUP BY op_type, service_type",
        pa,
    ).fetchall()
    txs = db.execute(f"SELECT * FROM mch_transactions WHERE merchant_id=?{dsql} ORDER BY local_date DESC, local_time DESC LIMIT 100", pa).fetchall()
    linked_mills = mills_for_merchant(db, mid, d1, d2)
    if request.args.get("export"):
        alltx = db.execute(f"SELECT * FROM mch_transactions WHERE merchant_id=?{dsql} ORDER BY local_date DESC, local_time DESC", pa).fetchall()
        labels = [
            ("معرف التاجر (PK)", m["id"]),
            ("كود المطحن (FK)", m["mill_terminal_id"] if "mill_terminal_id" in m.keys() else ""),
            ("التاجر", m["name_ar"]), ("الاسم الإنجليزي", m["name_en"]), ("الحالة", status_ar(m, len(keys))), ("سبب الرفض", m["reject_reason"]),
            ("المحافظة", m["governorate"]), ("اسم المسئول", m["manager"]), ("الرقم القومي", m["national_id"]), ("الهاتف", m["phone"]),
            ("البريد", m["email"]), ("النشاط", m["activity"]), ("الخدمة", m["service"]), ("العنوان", m["address"]),
            ("نوع الماكينة", m["machine_type"]), ("مسلسل الماكينة", m["machine_serial"]), ("كود ضامن", m["guarantor_code"]),
            ("السجل التجاري", m["commercial_reg"]), ("البطاقة الضريبية", m["tax_card"]), ("الرخصة", m["license"]),
            ("البنك", m["bank"]), ("IBAN", m["iban"]), ("تاريخ التعاقد", m["contract_date"]),
        ]
        sheets = {
            "بيانات التاجر": (["البند", "القيمة"], [(l, v) for l, v in labels if v]),
            "المفاتيح": (["النوع", "TID", "MID"], [(k["key_type"], k["tid"], k["mid"]) for k in keys]),
            "العمليات": (
                ["التاريخ", "الوقت", "النوع", "الخدمة", "المبلغ", "RefNum", "TID", "MID", "الكارت"],
                [(x["local_date"], x["local_time"], x["op_type"], x["service_type"], x["amount"], x["refnum"], x["termid"], x["entityid"], x["mask_pan"]) for x in alltx],
            ),
        }
        if linked_mills:
            sheets["المطاحن المرتبطة"] = (
                ["رقم الجهاز", "اسم المطحن", "المحافظة", "الحالة", "عدد العمليات", "مبيعات المطحن (جنيه)", "ملاحظات"],
                [(lm["terminal_id"], lm["mill_name"], lm["region"], lm["status"], lm["tx_count"], round((lm["sales_cents"] or 0) / 100.0, 2), lm["note"]) for lm in linked_mills],
            )
        return xlsx_response(sheets, f"merchant_{mid}.xlsx")
    if "link_csrf" not in session:
        session["link_csrf"] = secrets.token_urlsafe(24)
    linked_tids = {lm["terminal_id"] for lm in linked_mills}
    all_mills = list_all_mills(db, prefer_gov=m["governorate"] or "")
    available_mills = [ml for ml in all_mills if ml["terminal_id"] not in linked_tids]
    jr = json.loads(m["raw_request"]) if m["raw_request"] else {}
    jp = json.loads(m["raw_response"]) if m["raw_response"] else {}
    mill_fk = (m["mill_terminal_id"] or "") if "mill_terminal_id" in m.keys() else ""
    return render_template(
        "merchant.html",
        m=m, keys=keys, stats=stats, txs=txs, jr=jr, jp=jp, d1=d1, d2=d2,
        linked_mills=linked_mills, available_mills=available_mills,
        link_csrf=session["link_csrf"], mill_fk=mill_fk,
    )


@bp.route("/merchant/<int:mid>/link-mill", methods=["POST"])
def link_mill(mid: int):
    db = get_db()
    if not db.execute("SELECT 1 FROM mch_merchants WHERE id=?", (mid,)).fetchone():
        abort(404)
    if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session.get("link_csrf", ""))):
        abort(400)
    terminal_id = request.form.get("terminal_id", "").strip().upper()
    note = request.form.get("note", "").strip()
    if not terminal_id:
        flash("اختر مطحنًا أولاً", "err")
        return redirect(url_for("merchants.merchant", mid=mid))
    has_mills = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mills_profile'").fetchone()
    if not has_mills or not db.execute("SELECT 1 FROM mills_profile WHERE terminal_id=?", (terminal_id,)).fetchone():
        flash(f"المطحن رقم {terminal_id} غير مسجل في نظام المطاحن", "err")
        return redirect(url_for("merchants.merchant", mid=mid))
    ensure_link_schema(db)
    who = request.environ.get("smart.account", "")
    created = link_mill_merchant(db, terminal_id, mid, note=note, created_by=who)
    db.commit()
    if created:
        flash(f"تم ربط التاجر بالمطحن {terminal_id} بنجاح", "ok")
    else:
        flash(f"المطحن {terminal_id} مرتبط بالفعل بهذا التاجر", "ok")
    return redirect(url_for("merchants.merchant", mid=mid))


@bp.route("/merchant/<int:mid>/unlink-mill/<path:terminal_id>", methods=["POST"])
def unlink_mill(mid: int, terminal_id: str):
    db = get_db()
    if not db.execute("SELECT 1 FROM mch_merchants WHERE id=?", (mid,)).fetchone():
        abort(404)
    if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session.get("link_csrf", ""))):
        abort(400)
    ensure_link_schema(db)
    removed = unlink_mill_merchant(db, terminal_id, mid)
    db.commit()
    if removed:
        flash(f"تم إلغاء الربط مع المطحن {terminal_id.strip().upper()}", "ok")
    else:
        flash("لم يتم العثور على رابط مطابق لإلغائه", "err")
    return redirect(url_for("merchants.merchant", mid=mid))


@bp.route("/merchant/<int:mid>/edit", methods=["GET", "POST"])
def edit_merchant(mid: int):
    db = get_db()
    m = db.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
    if not m:
        abort(404)
    if "edit_csrf" not in session:
        session["edit_csrf"] = secrets.token_urlsafe(24)
    values = {k: (m[k] or "") for k, _ in EDIT_FIELDS}
    if request.method == "POST":
        if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session["edit_csrf"])):
            abort(400)
        new = {k: (" ".join(request.form.get(k, "").split()) if k != "notes" else request.form.get(k, "").strip()) for k, _ in EDIT_FIELDS}
        new["governorate"] = gov_norm(new["governorate"]) or new["governorate"]
        errors = []
        if not new["name_ar"] and not new["name_en"]:
            errors.append("اسم التاجر مطلوب (بالعربية أو بالإنجليزية).")
        if not new["governorate"]:
            errors.append("المحافظة مطلوبة.")
        errors += [f"حقل «{lab}» أطول من المسموح (500 حرف)." for k, lab in EDIT_FIELDS if len(new[k]) > 500]
        if errors:
            for e in errors:
                flash(e, "err")
            values = new
        else:
            changes = [(k, m[k] or "", new[k]) for k, _ in EDIT_FIELDS if (m[k] or "") != new[k]]
            if not changes:
                flash("لا توجد تغييرات للحفظ", "ok")
                return redirect(url_for("merchants.merchant", mid=mid))
            sets = ", ".join(f"{k}=?" for k, _, _ in changes)
            db.execute(f"UPDATE mch_merchants SET {sets}, updated_at=? WHERE id=?", [v or None for _, _, v in changes] + [now_str(), mid])
            who = request.environ.get("smart.account", "")
            for k, old, val in changes:
                db.execute("INSERT INTO mch_edit_log(merchant_id,field,old_value,new_value,changed_by,changed_at) VALUES(?,?,?,?,?,?)", (mid, k, old, val, who, now_str()))
            if any(k == "governorate" for k, _, _ in changes):
                db.execute("UPDATE mch_transactions SET gov=? WHERE merchant_id=?", (new["governorate"], mid))
            db.commit()
            flash(f"تم حفظ {len(changes)} تعديل على بيانات التاجر", "ok")
            return redirect(url_for("merchants.merchant", mid=mid))
    log = db.execute("SELECT * FROM mch_edit_log WHERE merchant_id=? ORDER BY id DESC LIMIT 20", (mid,)).fetchall()
    labels = dict(EDIT_FIELDS)
    return render_template("edit_merchant.html", m=m, fields=EDIT_FIELDS, values=values, log=log, labels=labels, csrf=session["edit_csrf"])


@bp.route("/merchant/<int:mid>/reject", methods=["POST"])
def reject_merchant(mid: int):
    db = get_db()
    if db.execute("SELECT 1 FROM mch_merchant_keys WHERE merchant_id=?", (mid,)).fetchone():
        flash("لا يمكن رفض تاجر له رد مسجل — احذف مفاتيح الرد أولاً", "err")
    else:
        db.execute(
            "UPDATE mch_merchants SET rejected=1, reject_reason=?, rejected_at=?, updated_at=? WHERE id=?",
            (request.form.get("reason", "").strip(), now_str(), now_str(), mid),
        )
        db.commit()
        flash("تم تغيير الحالة إلى: تم رفض الطلب", "ok")
    return redirect(url_for("merchants.merchant", mid=mid))


@bp.route("/merchant/<int:mid>/unreject", methods=["POST"])
def unreject_merchant(mid: int):
    db = get_db()
    db.execute("UPDATE mch_merchants SET rejected=0, reject_reason=NULL, rejected_at=NULL, updated_at=? WHERE id=?", (now_str(), mid))
    db.commit()
    flash("تم إلغاء الرفض — عادت الحالة إلى بانتظار الرد", "ok")
    return redirect(url_for("merchants.merchant", mid=mid))


@bp.route("/merchant/<int:mid>/response", methods=["POST"])
def add_response(mid: int):
    db = get_db()
    f = request.form
    tc, ts_ = f.get("tid_cash", "").strip().upper(), f.get("tid_sale", "").strip().upper()
    mc, ms = digits(f.get("mid_cash")), digits(f.get("mid_sale"))
    err = None
    if not (tc or ts_ or mc or ms):
        err = "أدخل مفتاحاً واحداً على الأقل"
    elif tc and not tc.startswith("H"):
        err = "TID الخاص بـ CICO يجب أن يبدأ بالحرف H"
    elif ts_ and not ts_.startswith("SM"):
        err = "TID الخاص بقبول البطاقات PSP يجب أن يبدأ بـ SM"
    else:
        for tid in (tc, ts_):
            o = tid and db.execute("SELECT merchant_id FROM mch_merchant_keys WHERE tid=? AND merchant_id<>?", (tid, mid)).fetchone()
            if o:
                err = f"الكود {tid} مسجل بالفعل لتاجر آخر (رقم {o[0]})"
    if err:
        flash(err, "err")
        return redirect(url_for("merchants.merchant", mid=mid))
    upsert_key(db, mid, "CICO", tc, mc, None)
    upsert_key(db, mid, "PSP", ts_, ms, None)
    raw = json.dumps(
        {"إدخال يدوي": now_str(), "TID CASH": tc, "MID CASH": mc, "TID SALE": ts_, "MID SALE": ms, "ملاحظات": f.get("notes", "").strip()},
        ensure_ascii=False,
    )
    db.execute(
        "UPDATE mch_merchants SET has_response=1, rejected=0, reject_reason=NULL, rejected_at=NULL, raw_response=?, updated_at=? WHERE id=?",
        (raw, now_str(), mid),
    )
    relink(db)
    db.commit()
    flash("تم تسجيل الرد وربط العمليات الخاصة بالمفاتيح", "ok")
    return redirect(url_for("merchants.merchant", mid=mid))


@bp.route("/key/<int:kid>/delete", methods=["POST"])
def delete_key(kid: int):
    db = get_db()
    k = db.execute("SELECT merchant_id FROM mch_merchant_keys WHERE id=?", (kid,)).fetchone()
    if not k:
        abort(404)
    db.execute("DELETE FROM mch_merchant_keys WHERE id=?", (kid,))
    if not db.execute("SELECT 1 FROM mch_merchant_keys WHERE merchant_id=?", (k[0],)).fetchone():
        db.execute("UPDATE mch_merchants SET has_response=0 WHERE id=?", (k[0],))
    relink(db)
    db.commit()
    flash("تم حذف المفتاح", "ok")
    return redirect(url_for("merchants.merchant", mid=k[0]))
