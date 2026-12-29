import re
import sqlite3
import threading
import uuid
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from flask import Blueprint, current_app, flash, redirect, render_template, request, send_file, url_for
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from werkzeug.utils import secure_filename

from mills_app.application.import_service import (
    IMPORT_THREADS, QUEUE_LOCK, clean, column_mapping, detect_best_sheet, dt, mapped_value, money, run_import_job, time_str, validate_core_columns,
)
from mills_app.infrastructure.db import BASE, conn, db_write_with_retry
from mills_app.presentation.context import can, current_region, deny, month_range

bp = Blueprint("imports", __name__)


@bp.route("/reconcile", methods=["POST"])
def reconcile():
    if not can("mills_add"):
        return deny()
    f = request.files.get("file")
    if not f or not f.filename or not f.filename.lower().endswith(".xlsx"):
        flash("اختر ملف Excel للمطابقة", "error")
        return redirect(url_for("imports.uploads"))
    temp = None
    try:
        with NamedTemporaryFile(suffix=".xlsx", delete=False, dir=str(BASE / "data")) as tf:
            temp = Path(tf.name)
            f.save(tf)
        wb = load_workbook(str(temp), read_only=True, data_only=True)
        sheet = request.form.get("sheet") or "MillTRans"
        if sheet not in wb.sheetnames:
            if len(wb.sheetnames) == 1:
                sheet = wb.sheetnames[0]
            else:
                raise ValueError("الشيت غير موجود: " + sheet)
        ws = wb[sheet]
        it = ws.iter_rows(values_only=True)
        cols = column_mapping(next(it))
        validate_core_columns(cols)
        region = current_region()
        start, end = month_range()
        with conn() as c:
            region_sql = " AND m.region=?" if region != "الكل" else ""
            bind = [start, end] + ([region] if region != "الكل" else [])
            db_records = {
                r["transaction_key"]: (r["transaction_status"], r["amount_cents"])
                for r in c.execute(
                    "SELECT t.transaction_key,t.transaction_status,t.amount_cents FROM mill_transactions t "
                    "JOIN mills_profile m ON m.terminal_id=t.terminal_id WHERE t.transaction_day BETWEEN ? AND ?" + region_sql,
                    bind,
                )
            }
            profiles = {r["terminal_id"]: r["region"] for r in c.execute("SELECT terminal_id,region FROM mills_profile")}
        counts = {"source": 0, "amount": 0, "in_db": 0, "found_amount": 0, "missing": 0, "missing_amount": 0, "failed": 0}
        problems, seen_keys = [], set()
        for nr, row in enumerate(it, start=2):
            if not any(x is not None and str(x).strip() for x in row):
                continue
            val = lambda name: mapped_value(row, cols, name)
            term = clean(val("TERMID"))
            if region != "الكل" and profiles.get(term) != region:
                continue
            try:
                day = dt(val("TRANDATE"))
                if not start <= day <= end:
                    continue
                pan = clean(val("MASK_PAN"))
                cents = money(val("8"))
                if not pan:
                    raise ValueError("رقم البطاقة فارغ")
                code = clean(val("RESPCODE"))
                if code not in ("0", "00"):
                    continue
                key = "|".join([term, pan, day, time_str(val("LOCAL_TIME")), str(cents), clean(val("REFNUM")), clean(val("MSGTYPE")), clean(val("PCODE"))])
                counts["source"] += 1
                counts["amount"] += cents
                if key in seen_keys:
                    problems.append([nr, term, day, clean(val("REFNUM")), pan, cents / 100, "مكرر داخل الملف المصدر"])
                    continue
                seen_keys.add(key)
                existing = db_records.get(key)
                if existing and existing[0] == "Success":
                    counts["in_db"] += 1
                    counts["found_amount"] += cents
                else:
                    counts["missing"] += 1
                    counts["missing_amount"] += cents
                    reason = "موجود بحالة " + existing[0] if existing else ("رقم الجهاز غير مسجل" if term not in profiles else "غير موجود في قاعدة البيانات")
                    problems.append([nr, term, day, clean(val("REFNUM")), pan, cents / 100, reason])
            except (ValueError, TypeError, OverflowError) as exc:
                counts["failed"] += 1
                problems.append([nr, term, "", clean(val("REFNUM")), clean(val("MASK_PAN")), clean(val("8")), str(exc)])
        wb.close()
        report = Workbook()
        sh = report.active
        sh.title = "مطابقة الحركات"
        sh.append(["تقرير مطابقة الحركات - ملف Excel مقابل قاعدة بيانات البرنامج"])
        sh.append(["المحافظة", region, "من", start, "إلى", end])
        sh.append(["عدد الحركات الناجحة في المصدر", counts["source"], "مجموع المصدر (جنيه)", counts["amount"] / 100])
        sh.append(["الموجودة بنجاح في القاعدة", counts["in_db"], "مجموع الموجودة (جنيه)", counts["found_amount"] / 100])
        sh.append(["الناقصة / غير الناجحة", counts["missing"], "مجموعها (جنيه)", counts["missing_amount"] / 100])
        sh.append(["صفوف غير صالحة", counts["failed"]])
        sh.append([])
        sh.append(["رقم الصف", "الجهاز", "التاريخ", "رقم المرجع", "البطاقة المقنعة", "المبلغ بالجنيه", "السبب"])
        for p in problems:
            sh.append(p)
        sh.freeze_panes = "A9"
        for cell in sh[8]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="185A8C")
        for col, wid in {"A": 17, "B": 20, "C": 17, "D": 25, "E": 28, "F": 21, "G": 44}.items():
            sh.column_dimensions[col].width = wid
        sh.auto_filter.ref = f"A8:G{max(8, sh.max_row)}"
        output = BytesIO()
        report.save(output)
        output.seek(0)
        return send_file(output, as_attachment=True, download_name="mills_reconciliation.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as exc:
        current_app.logger.exception("Reconciliation failed")
        flash("تعذر إجراء المطابقة: " + str(exc)[:180], "error")
        return redirect(url_for("imports.uploads"))
    finally:
        if temp:
            temp.unlink(missing_ok=True)


@bp.route("/uploads", methods=["GET", "POST"])
def uploads():
    if request.method == "POST":
        if not can("mills_add"):
            return deny()
        f = request.files.get("file")
        kind = request.form.get("kind", "transactions")
        if kind not in ("mills", "transactions") or not f or not f.filename or not f.filename.lower().endswith(".xlsx"):
            flash("يجب تحديد نوع الملف ورفع ملف XLSX", "error")
            return redirect(url_for("imports.uploads"))
        dest = None
        with QUEUE_LOCK:
            try:
                with conn() as c:
                    active = c.execute("SELECT 1 FROM import_jobs WHERE status IN ('running','queued') LIMIT 1").fetchone()
                if active:
                    flash("يوجد استيراد جارٍ. يمكنك تصفح الصفحات حتى اكتماله.", "error")
                    return redirect(url_for("imports.uploads"))
                bid = str(uuid.uuid4())
                _ = secure_filename(f.filename) or "upload.xlsx"
                dest = BASE / "data" / ("incoming_" + bid + ".xlsx")
                f.save(dest)
                requested_sheet = (request.form.get("sheet") or "").strip()
                wb_probe = load_workbook(str(dest), read_only=True, data_only=True)
                try:
                    sheet = detect_best_sheet(wb_probe, kind=kind, requested=requested_sheet)
                finally:
                    wb_probe.close()
                db_write_with_retry(lambda c: c.execute("INSERT INTO import_jobs(id,filename,kind,sheet,status) VALUES(?,?,?,?,?)", (bid, f.filename[:240], kind, sheet, "queued")))
            except ValueError as exc:
                if dest:
                    dest.unlink(missing_ok=True)
                flash("تعذر اختيار الشيت تلقائيًا: " + str(exc)[:180], "error")
                return redirect(url_for("imports.uploads"))
            except sqlite3.OperationalError:
                if dest:
                    dest.unlink(missing_ok=True)
                current_app.logger.exception("Could not register import job")
                flash("قاعدة البيانات مشغولة حاليًا. أغلق أي نسخة أخرى من البرنامج وأعد المحاولة بعد قليل.", "error")
                return redirect(url_for("imports.uploads"))
        logger = current_app.logger
        thread = threading.Thread(target=run_import_job, args=(logger, bid, str(dest), f.filename, kind, sheet), daemon=True)
        IMPORT_THREADS[bid] = thread
        thread.start()
        flash("تم قبول الملف وبدأ الاستيراد في الخلفية. يمكنك استخدام بقية الصفحات.", "ok")
        return redirect(url_for("imports.uploads"))
    with conn() as c:
        jobs = [dict(r) for r in c.execute("SELECT * FROM import_jobs ORDER BY started_at DESC LIMIT 30")]
        batches = [dict(r) for r in c.execute("SELECT * FROM upload_batches ORDER BY created_at DESC LIMIT 30")]
        audit = [dict(r) for r in c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 30")]
        for b in batches:
            b["issue_count"] = c.execute("SELECT COUNT(*) FROM import_issues WHERE batch_id=?", (b["id"],)).fetchone()[0]
    return render_template("uploads.html", jobs=jobs, batches=batches, audit=audit)


@bp.route("/uploads/history/<batch_id>/delete", methods=["POST"])
def delete_upload_history(batch_id: str):
    if not can("mills_delete"):
        return ("Access denied: no delete permission", 403)
    if not re.fullmatch(r"[a-fA-F0-9-]{36}", batch_id):
        return ("رقم سجل غير صالح", 400)
    with conn() as c:
        job = c.execute("SELECT status FROM import_jobs WHERE id=?", (batch_id,)).fetchone()
        batch = c.execute("SELECT id FROM upload_batches WHERE id=?", (batch_id,)).fetchone()
        if not job and not batch:
            flash("سجل الاستيراد غير موجود", "error")
            return redirect(url_for("imports.uploads"))
        if job and job["status"] in ("running", "queued"):
            flash("لا يمكن حذف سجل الاستيراد أثناء تنفيذ المهمة", "error")
            return redirect(url_for("imports.uploads"))
        c.execute("DELETE FROM import_issues WHERE batch_id=?", (batch_id,))
        c.execute("DELETE FROM audit_log WHERE batch_id=?", (batch_id,))
        c.execute("DELETE FROM import_jobs WHERE id=?", (batch_id,))
        c.execute("DELETE FROM upload_batches WHERE id=?", (batch_id,))
    flash("تم حذف سجل الاستيراد دون حذف حركات المطاحن", "ok")
    return redirect(url_for("imports.uploads"))


@bp.route("/uploads/issues/<batch_id>.xlsx")
def download_import_issues(batch_id: str):
    with conn() as c:
        batch = c.execute("SELECT id,file_name,created_at FROM upload_batches WHERE id=?", (batch_id,)).fetchone()
        if not batch:
            return ("عملية الاستيراد غير موجودة", 404)
        rows = c.execute("SELECT source_row,issue_type,field_name,field_value,terminal_id,reason,original_row FROM import_issues WHERE batch_id=? ORDER BY source_row,id", (batch_id,))
        wb = Workbook(write_only=True)
        ws = wb.create_sheet("أخطاء الاستيراد")
        ws.append(["رقم الصف في Excel", "نوع المشكلة", "العمود", "القيمة", "رقم الجهاز", "سبب الخطأ", "بيانات الصف الأصلية"])
        for r in rows:
            ws.append(list(r))
        output = BytesIO()
        wb.save(output)
        output.seek(0)
    return send_file(output, as_attachment=True, download_name="import_errors_" + batch_id[:8] + ".xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
