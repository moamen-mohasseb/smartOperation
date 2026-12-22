import io
import openpyxl
from flask import Blueprint, render_template, request, send_file

from merchant_app.infrastructure.db import get_db
from merchant_app.infrastructure.repositories.merchant_repository import TX_SELECT
from merchant_app.presentation.context import PAGE_SIZE, cur_gov, paged, period

bp = Blueprint("transactions", __name__)


def tx_query():
    a = request.args
    w, p = [], {}
    q = a.get("q", "").strip()
    if q:
        w.append(
            "(t.refnum LIKE :q OR t.termid LIKE :q OR t.entityid LIKE :q OR t.mask_pan LIKE :q OR t.acceptor_name LIKE :q "
            "OR m.name_ar LIKE :q OR m.name_en LIKE :q OR m.national_id LIKE :q OR m.phone LIKE :q "
            "OR m.guarantor_code LIKE :q OR m.machine_serial LIKE :q)"
        )
        p["q"] = f"%{q}%"
    if a.get("type") in ("CICO", "PSP"):
        w.append("t.op_type=:type")
        p["type"] = a["type"]
    if a.get("service") in ("Cash In", "Cash Out", "Sale"):
        w.append("t.service_type=:service")
        p["service"] = a["service"]
    d1, d2 = period()
    if d1:
        w.append("t.local_date>=:d1")
        p["d1"] = d1
    if d2:
        w.append("t.local_date<=:d2")
        p["d2"] = d2
    if a.get("merchant_id"):
        w.append("t.merchant_id=:mid")
        p["mid"] = a["merchant_id"]
    if a.get("linked") == "1":
        w.append("t.merchant_id IS NOT NULL")
    if a.get("linked") == "0":
        w.append("t.merchant_id IS NULL")
    if cur_gov():
        w.append("t.gov=:gov")
        p["gov"] = cur_gov()
    if a.get("batch_id"):
        w.append("t.batch_id=:b")
        p["b"] = a["batch_id"]
    return (" WHERE " + " AND ".join(w)) if w else "", p


@bp.route("/transactions")
def transactions():
    db = get_db()
    where, p = tx_query()
    tot = db.execute(
        f"SELECT COUNT(*), COALESCE(SUM(t.amount),0), COUNT(DISTINCT t.merchant_id) "
        f"FROM mch_transactions t LEFT JOIN mch_merchants m ON m.id=t.merchant_id{where}",
        p,
    ).fetchone()
    if request.args.get("export"):
        rows = db.execute(f"{TX_SELECT}{where} ORDER BY t.local_date DESC, t.local_time DESC", p).fetchall()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "transactions"
        ws.sheet_view.rightToLeft = True
        ws.append([
            "النوع", "الخدمة", "التاريخ", "الوقت", "المبلغ", "RefNum", "TID", "MID", "اسم التاجر", "الاسم الإنجليزي",
            "الرقم القومي", "الهاتف", "المحافظة", "النشاط", "كود ضامن", "مسلسل الماكينة", "البنك", "IBAN", "الكارت", "العنوان",
        ])
        for r in rows:
            ws.append([
                r["op_type"], r["service_type"], r["local_date"], r["local_time"], r["amount"], r["refnum"],
                r["termid"], r["entityid"], r["name_ar"] or r["acceptor_name"], r["name_en"], r["national_id"],
                r["phone"], r["governorate"] or r["address1"], r["activity"], r["guarantor_code"],
                r["machine_serial"], r["bank"], r["iban"], r["mask_pan"], r["m_address"] or r["address1"],
            ])
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(
            bio,
            as_attachment=True,
            download_name="transactions.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    page, pages, qs = paged(tot[0])
    rows = db.execute(f"{TX_SELECT}{where} ORDER BY t.local_date DESC, t.local_time DESC LIMIT {PAGE_SIZE} OFFSET {(page-1)*PAGE_SIZE}", p).fetchall()
    return render_template("transactions.html", rows=rows, tot=tot, page=page, pages=pages, qs=qs, a=request.args)
