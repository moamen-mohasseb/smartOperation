import datetime as dt
import os
import openpyxl
from flask import Blueprint, flash, redirect, render_template, request, url_for

from merchant_app.application.import_service import PROCESSORS, detect
from merchant_app.infrastructure.db import UPLOAD_DIR, get_db
from merchant_app.presentation.context import cur_month

bp = Blueprint("uploads", __name__)


@bp.route("/upload", methods=["GET", "POST"])
def upload():
    results = []
    if request.method == "POST":
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files:
            flash("لم يتم اختيار ملفات", "err")
        conn = get_db()
        items = []
        for f in files:
            name = os.path.basename(f.filename)
            path = os.path.join(str(UPLOAD_DIR), dt.datetime.now().strftime("%Y%m%d_%H%M%S_") + name)
            f.save(path)
            try:
                wb = openpyxl.load_workbook(path, data_only=True)
                kind, info = detect(name, wb)
                if not info:
                    results.append(dict(error=True, filename=name, msg="تعذر التعرف على أعمدة الملف (لا طلب ولا رد ولا عمليات)"))
                else:
                    items.append((name, kind, info))
            except Exception as e:
                results.append(dict(error=True, filename=name, msg=f"{type(e).__name__}: {e}"))
        order = {"request": 0, "response": 1, "merchants_export": 2, "transactions": 3}
        items.sort(key=lambda x: (order[x[1]], x[0]))
        who = request.environ.get("smart.account", "")
        for name, kind, info in items:
            try:
                if kind == "merchants_export":
                    res = PROCESSORS[kind](conn, name, info, changed_by=who)
                else:
                    res = PROCESSORS[kind](conn, name, info)
                conn.commit()
                results.append(res)
            except Exception as e:
                conn.rollback()
                results.append(dict(error=True, filename=name, msg=f"{type(e).__name__}: {e}"))
    return render_template("upload.html", results=results)


@bp.route("/batches")
def batches():
    mon = cur_month()
    rows = get_db().execute(
        "SELECT * FROM mch_batches" + (" WHERE substr(uploaded_at,1,7)=?" if mon else "") + " ORDER BY id DESC",
        [mon] if mon else [],
    ).fetchall()
    return render_template("batches.html", rows=rows)


@bp.route("/batches/<int:bid>/delete", methods=["POST"])
def delete_batch(bid: int):
    db = get_db()
    b = db.execute("SELECT * FROM mch_batches WHERE id=?", (bid,)).fetchone()
    if b and b["kind"] == "transactions":
        db.execute("DELETE FROM mch_transactions WHERE batch_id=?", (bid,))
        db.execute("DELETE FROM mch_batches WHERE id=?", (bid,))
        db.commit()
        flash("تم حذف ملف العمليات وعملياته", "ok")
    else:
        flash("يمكن حذف ملفات العمليات فقط", "err")
    return redirect(url_for("uploads.batches"))
