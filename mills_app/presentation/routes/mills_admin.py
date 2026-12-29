import hmac
import re
import secrets
import sqlite3
from flask import Blueprint, flash, redirect, render_template, request, session, url_for

from mills_app.application.import_service import clean
from mills_app.infrastructure.db import conn
from mills_app.presentation.context import CODE_FIELDS, can, cleanup_filter, current_region, deny, region_filter
from smart.infrastructure.db.mill_merchant_link_repo import (
    ensure_link_schema,
    link_mill_merchant,
    links_by_terminal,
    list_all_merchants,
    unlink_mill_merchant,
)

bp = Blueprint("mills_admin", __name__)


@bp.route("/mills")
def mills():
    if "mills_add_csrf" not in session:
        session["mills_add_csrf"] = secrets.token_urlsafe(24)
    if "mills_link_csrf" not in session:
        session["mills_link_csrf"] = secrets.token_urlsafe(24)
    rf, ra = region_filter()
    region = current_region()
    with conn() as c:
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT m.*,COUNT(t.id) n,COALESCE(SUM(t.amount_cents),0) amount "
                "FROM mills_profile m LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id"
                + (" WHERE " + rf if rf else "")
                + " GROUP BY m.terminal_id ORDER BY m.region,m.mill_name",
                ra,
            )
        ]
        linked_by_term = links_by_terminal(c, [r["terminal_id"] for r in rows])
        all_merchants = list_all_merchants(c, prefer_region="" if region == "الكل" else region)
    return render_template(
        "mills.html",
        rows=rows,
        linked_by_term=linked_by_term,
        all_merchants=all_merchants,
        can_link_merchant=can("mills_add"),
        can_view_merchants=can("merchants_view"),
        mills_link_csrf=session["mills_link_csrf"],
    )


@bp.route("/mills/link-merchant", methods=["POST"])
def link_merchant():
    if not can("mills_add"):
        return deny()
    if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session.get("mills_link_csrf", ""))):
        return ("طلب غير صالح. افتح صفحة المطاحن مجددًا وأعد المحاولة.", 400)
    terminal = clean(request.form.get("terminal_id")).upper()
    raw_mid = clean(request.form.get("merchant_id"))
    note = clean(request.form.get("note"))
    try:
        merchant_id = int(raw_mid)
    except (TypeError, ValueError):
        merchant_id = 0
    if not terminal or merchant_id <= 0:
        flash("يرجى اختيار المطحن والتاجر معًا.", "error")
        return redirect(url_for("mills_admin.mills"))
    with conn() as c:
        if not c.execute("SELECT 1 FROM mills_profile WHERE terminal_id=?", (terminal,)).fetchone():
            flash(f"رقم الجهاز {terminal} غير موجود.", "error")
            return redirect(url_for("mills_admin.mills"))
        has_merchants = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mch_merchants'").fetchone()
        if not has_merchants or not c.execute("SELECT 1 FROM mch_merchants WHERE id=?", (merchant_id,)).fetchone():
            flash(f"التاجر رقم {merchant_id} غير موجود في نظام التجار.", "error")
            return redirect(url_for("mills_admin.mills"))
        ensure_link_schema(c)
        created = link_mill_merchant(c, terminal, merchant_id, note=note, created_by=request.environ.get("smart.account", ""))
    if created:
        flash(f"تم ربط المطحن {terminal} بالتاجر #{merchant_id} بنجاح.", "ok")
    else:
        flash(f"المطحن {terminal} مرتبط بالفعل بالتاجر #{merchant_id}.", "ok")
    return redirect(url_for("mills_admin.mills"))


@bp.route("/mills/unlink-merchant", methods=["POST"])
def unlink_merchant():
    if not can("mills_add"):
        return deny()
    if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session.get("mills_link_csrf", ""))):
        return ("طلب غير صالح. افتح صفحة المطاحن مجددًا وأعد المحاولة.", 400)
    terminal = clean(request.form.get("terminal_id")).upper()
    try:
        merchant_id = int(clean(request.form.get("merchant_id")))
    except (TypeError, ValueError):
        merchant_id = 0
    if not terminal or merchant_id <= 0:
        flash("بيانات إلغاء الربط غير مكتملة.", "error")
        return redirect(url_for("mills_admin.mills"))
    with conn() as c:
        ensure_link_schema(c)
        removed = unlink_mill_merchant(c, terminal, merchant_id)
    if removed:
        flash(f"تم إلغاء الربط بين {terminal} والتاجر #{merchant_id}.", "ok")
    else:
        flash("لم يتم العثور على رابط مطابق.", "error")
    return redirect(url_for("mills_admin.mills"))


@bp.route("/mills/new", methods=["POST"])
def add_mill_manual():
    if not can("mills_add"):
        return deny()
    if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session.get("mills_add_csrf", ""))):
        return ("طلب غير صالح. افتح صفحة المطاحن مجددًا وأعد المحاولة.", 400)
    terminal = clean(request.form.get("terminal_id")).upper()
    name = clean(request.form.get("mill_name"))
    region = clean(request.form.get("region"))
    status = clean(request.form.get("status")) or "نشط"
    if not terminal or len(terminal) > 50 or not re.fullmatch(r"[A-Z0-9_-]+", terminal):
        flash("رقم الجهاز مطلوب، ويسمح بالأحرف الإنجليزية والأرقام والشرطة فقط (حتى 50 حرفًا).", "error")
        return redirect(url_for("mills_admin.mills"))
    if not name or len(name) > 200:
        flash("يرجى إدخال اسم المطحن (حتى 200 حرف).", "error")
        return redirect(url_for("mills_admin.mills"))
    if not region or len(region) > 100:
        flash("يرجى إدخال المحافظة (حتى 100 حرف).", "error")
        return redirect(url_for("mills_admin.mills"))
    if status not in ("نشط", "متوقف"):
        flash("حالة المطحن غير صالحة.", "error")
        return redirect(url_for("mills_admin.mills"))
    try:
        with conn() as c:
            c.execute("INSERT INTO mills_profile(terminal_id,mill_name,region,status) VALUES(?,?,?,?)", (terminal, name, region, status))
    except sqlite3.IntegrityError:
        flash("رقم الجهاز مسجل بالفعل؛ لم يتم تعديل بيانات المطحن الموجود.", "error")
    else:
        session["selected_region"] = region
        flash("تمت إضافة المطحن بنجاح.", "ok")
    return redirect(url_for("mills_admin.mills"))


@bp.route("/cleanup", methods=["GET", "POST"])
def cleanup():
    if not can("mills_delete"):
        return deny()
    if "mills_cleanup_csrf" not in session:
        session["mills_cleanup_csrf"] = secrets.token_urlsafe(24)
    ctx = {"fields": CODE_FIELDS, "f": {"field": "terminal_id", "mode": "exact", "code": "", "date_from": "", "date_to": ""}, "result": None, "csrf": session["mills_cleanup_csrf"]}
    if request.method == "POST":
        if not hmac.compare_digest(str(request.form.get("csrf_token", "")), str(session["mills_cleanup_csrf"])):
            return ("طلب غير صالح. أعد فتح الصفحة وحاول مجددًا.", 400)
        flt, err = cleanup_filter(request.form)
        if err:
            flash(err, "error")
        else:
            ctx["f"] = flt
            with conn() as c:
                row = dict(
                    c.execute(
                        "SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) cents,COUNT(DISTINCT t.terminal_id) terminals,"
                        "MIN(t.transaction_day) d1,MAX(t.transaction_day) d2 FROM mill_transactions t WHERE " + flt["where"],
                        flt["args"],
                    ).fetchone()
                )
                if request.form.get("action") == "delete":
                    if request.form.get("confirm_text", "").strip() != "حذف" or str(row["n"]) != request.form.get("expect_n", "") or row["n"] == 0:
                        flash("لم يُحذف شيء: التأكيد غير صحيح أو تغيّر عدد العمليات منذ المعاينة. أعد المعاينة.", "error")
                    else:
                        c.execute("DELETE FROM mill_transactions WHERE id IN (SELECT t.id FROM mill_transactions t WHERE " + flt["where"] + ")", flt["args"])
                        c.execute(
                            "INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)",
                            ("manual-delete", None, flt["code"] if flt["field"] == "terminal_id" else "", f"حذف {row['n']} عملية — {flt['field']} {'يبدأ بـ' if flt['mode']=='prefix' else '='} {flt['code']} {flt['date_from']}..{flt['date_to']} — بواسطة {request.environ.get('smart.account','')}"),
                        )
                        flash(f"تم حذف {row['n']:,} عملية. سجل الحذف محفوظ في audit_log.", "ok")
                        return redirect(url_for("mills_admin.cleanup"))
                else:
                    row["sample"] = [dict(r) for r in c.execute("SELECT t.terminal_id,t.transaction_day,t.amount_cents,t.transaction_status,t.refnum FROM mill_transactions t WHERE " + flt["where"] + " ORDER BY t.transaction_day DESC,t.id DESC LIMIT 10", flt["args"])]
                    row["by_terminal"] = [dict(r) for r in c.execute("SELECT t.terminal_id,COUNT(*) n,SUM(t.amount_cents) cents FROM mill_transactions t WHERE " + flt["where"] + " GROUP BY t.terminal_id ORDER BY n DESC LIMIT 10", flt["args"])]
                    ctx["result"] = row
    return render_template("cleanup.html", **ctx)
