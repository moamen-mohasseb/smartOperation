import csv
import io
from flask import Blueprint, Response, request, send_file, stream_with_context
from openpyxl import Workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.styles import Alignment, Font, PatternFill

from mills_app.infrastructure.db import BASE, conn
from mills_app.infrastructure.repositories.mills_repository import (
    append_where, cards_analytics, conditions, duplicate_bucket, duplicate_sql, province_ranking,
)
from mills_app.presentation.context import current_region, month_range, params, region_filter, selected_month

bp = Blueprint("exports", __name__)


@bp.route("/export/cards-daily.xlsx")
def export_cards_daily():
    start, end = month_range()
    with conn() as c:
        daily, summary = cards_analytics(c, start, end, current_region())
    wb = Workbook()
    ws = wb.active
    ws.title = "البطاقات يوميا"
    ws.append(["Smart Digital Services - تقرير البطاقات المصروفة يوميًا"])
    ws.append(["المحافظة", current_region(), "الشهر", selected_month()])
    ws.append(["من", start, "إلى", end])
    ws.append([])
    ws.append(["التاريخ", "البطاقات المختلفة المصروفة", "البطاقات المستخدمة لأول مرة نهائيا"])
    for r in daily:
        ws.append([r["day"], r["unique_cards"], r["first_use_cards"]])
    ws.append(["إجمالي الشهر (بطاقات فريدة وليس جمع الأيام)", summary["cards_in_month"], summary["new_cards"]])
    ws.freeze_panes = "A6"
    for col, width in {"A": 43, "B": 32, "C": 40}.items():
        ws.column_dimensions[col].width = width
    for cell in ws[5]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="123C77")
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    try:
        ws.add_image(ExcelImage(str(BASE / "static" / "smart-logo.png")), "E1")
    except Exception:
        pass
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="cards_daily_" + selected_month() + ".xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/export/provinces-monthly.xlsx")
def export_provinces_monthly():
    start, end = month_range()
    with conn() as c:
        rows = province_ranking(c, start, end)
    wb = Workbook()
    ws = wb.active
    ws.title = "ترتيب المحافظات"
    ws.append(["Smart Digital Services - ترتيب صرف المحافظات"])
    ws.append(["الفترة", start, end])
    ws.append([])
    ws.append(["الترتيب", "المحافظة", "عدد العمليات الناجحة", "إجمالي الصرف (جنيه)", "مطاحن نشطة"])
    for i, r in enumerate(rows, 1):
        ws.append([i, r["region"], r["operations"], r["sales_cents"] / 100, r["active_mills"]])
        ws.cell(ws.max_row, 4).number_format = "#,##0.00"
    ws.freeze_panes = "A5"
    for col, width in {"A": 15, "B": 28, "C": 26, "D": 30, "E": 22}.items():
        ws.column_dimensions[col].width = width
    for cell in ws[4]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="123C77")
    try:
        ws.add_image(ExcelImage(str(BASE / "static" / "smart-logo.png")), "G1")
    except Exception:
        pass
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="provinces_monthly_" + selected_month() + ".xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/export/mills-monthly.xlsx")
def export_mills_monthly():
    start, end = month_range()
    mw, margs = region_filter("m")
    with conn() as c:
        rows = c.execute(
            "SELECT m.region,m.mill_name,m.terminal_id,COUNT(t.id) AS operations,COALESCE(SUM(t.amount_cents),0) AS sales_cents, MAX(t.transaction_day) AS last_day "
            "FROM mills_profile m LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id AND t.transaction_day BETWEEN ? AND ? AND t.transaction_status='Success' "
            + (" WHERE " + mw if mw else "")
            + " GROUP BY m.terminal_id,m.mill_name,m.region ORDER BY sales_cents DESC,operations DESC,m.mill_name,m.terminal_id",
            [start, end] + margs,
        ).fetchall()
    wb = Workbook()
    ws = wb.active
    ws.title = "مبيعات المطاحن"
    ws.append(["Smart Digital Services - تقرير المبيعات الشهرية للمطاحن"])
    ws.append(["المحافظة", current_region(), "الشهر", selected_month()])
    ws.append(["بداية الفترة", start, "نهاية الفترة", end])
    ws.append([])
    ws.append(["المحافظة", "اسم المطحن", "رقم الجهاز", "عدد العمليات الناجحة", "إجمالي المبيعات (جنيه)", "آخر تاريخ حركة"])
    count = total = 0
    for row in rows:
        ws.append([row["region"], row["mill_name"], row["terminal_id"], row["operations"], row["sales_cents"] / 100, row["last_day"] or ""])
        ws.cell(ws.max_row, 5).number_format = "#,##0.00"
        count += row["operations"]
        total += row["sales_cents"]
    ws.append(["الإجمالي", "", "", count, total / 100, ""])
    ws.cell(ws.max_row, 5).number_format = "#,##0.00"
    ws.freeze_panes = "A6"
    ws.auto_filter.ref = f"A5:F{ws.max_row - 1}"
    for col, width in {"A": 20, "B": 38, "C": 17, "D": 24, "E": 28, "F": 20}.items():
        ws.column_dimensions[col].width = width
    for cell in ws[5]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="123C77")
        cell.alignment = Alignment(horizontal="center")
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    try:
        ws.add_image(ExcelImage(str(BASE / "static" / "smart-logo.png")), "H1")
    except Exception:
        pass
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="mills_monthly_" + selected_month() + ".xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/export/duplicates.xlsx")
def export_duplicate_details():
    region = current_region()
    start, end = month_range()
    with conn() as c:
        window = request.args.get("window", "")
        if window not in ("day", "5min", "exact"):
            window = c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
        terminal = request.args.get("terminal", "").strip()
        pan = request.args.get("pan", "").strip()
        date_from = max(start, request.args.get("date_from") or start)
        date_to = min(end, request.args.get("date_to") or end)
        filters, qargs = [], []
        for val, expr in ((terminal, "d.terminal_id LIKE ?"), (pan, "d.masked_pan LIKE ?")):
            if val:
                filters.append(expr)
                qargs.append("%" + val + "%")
        if date_from:
            filters.append("substr(d.window_key,1,10)>=?")
            qargs.append(date_from)
        if date_to:
            filters.append("substr(d.window_key,1,10)<=?")
            qargs.append(date_to)
        dup_sql, dup_args = duplicate_sql(window, region, start, end)
        groupq = f"SELECT d.*,m.mill_name,m.region FROM ({dup_sql}) d JOIN mills_profile m ON d.terminal_id=m.terminal_id"
        if filters:
            groupq += " WHERE " + " AND ".join(filters)
        groupq += " ORDER BY d.last_at DESC LIMIT 3000"
        wb = Workbook(write_only=True)
        cover = wb.create_sheet("معلومات التقرير")
        cover.append(["Smart Digital Services - تقرير العمليات المكررة"])
        cover.append(["المحافظة", current_region()])
        cover.append(["الشهر", selected_month()])
        cover.append(["بداية الفترة", start])
        cover.append(["نهاية الفترة", end])
        try:
            cover.add_image(ExcelImage(str(BASE / "static" / "smart-logo.png")), "A7")
        except Exception:
            pass
        ws = wb.create_sheet("الحركات المكررة")
        ws.append(["المحافظة", "المطحن", "رقم الجهاز", "البطاقة المقنعة", "فترة التكرار", "المبلغ جنيه", "عدد المجموعة", "رقم الحركة", "تاريخ الحركة", "الحالة", "المرجع", "نوع العملية", "دفعة الاستيراد", "صف المصدر"])
        bucket = duplicate_bucket(window)
        for g in c.execute(groupq, dup_args + qargs):
            for t in c.execute(
                "SELECT id,transaction_date,transaction_status,refnum,msgtype,upload_batch_id,source_row FROM mill_transactions t "
                f"WHERE t.terminal_id=? AND t.masked_pan=? AND t.amount_cents=? AND {bucket}=? AND t.transaction_day BETWEEN ? AND ? ORDER BY t.transaction_date,t.id",
                (g["terminal_id"], g["masked_pan"], g["amount_cents"], g["window_key"], start, end),
            ):
                ws.append([g["region"], g["mill_name"], g["terminal_id"], g["masked_pan"], g["window_key"], g["amount_cents"] / 100, g["copies"], *list(t)])
        out = BytesIO()
        wb.save(out)
        out.seek(0)
    return send_file(out, as_attachment=True, download_name="duplicate_transactions.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/export/transactions.csv")
def export_transactions():
    p = params()
    where, args = conditions(p)
    rf, ra = region_filter()
    where = append_where(where, rf)
    args += ra

    def generate():
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(["id", "terminal_id", "mill_name", "region", "masked_pan", "transaction_date", "amount_egp", "transaction_status", "refnum", "upload_batch_id"])
        yield "\ufeff" + sio.getvalue()
        sio.seek(0)
        sio.truncate(0)
        with conn() as c:
            cur = c.execute("SELECT t.id,t.terminal_id,m.mill_name,m.region,t.masked_pan,t.transaction_date,t.amount_cents,t.transaction_status,t.refnum,t.upload_batch_id FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id" + where + " ORDER BY t.transaction_date DESC", args)
            for r in cur:
                x = list(r)
                x[6] = f"{x[6]/100:.2f}"
                w.writerow(x)
                yield sio.getvalue()
                sio.seek(0)
                sio.truncate(0)

    return Response(stream_with_context(generate()), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=transactions.csv"})


@bp.route("/export/alerts.csv")
def export_alerts():
    region = current_region()
    start, end = month_range()

    def generate():
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(["terminal_id", "masked_pan", "window_key", "amount_egp", "copies", "first_at", "last_at"])
        yield "\ufeff" + sio.getvalue()
        sio.seek(0)
        sio.truncate(0)
        with conn() as c:
            window = c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
            dup_sql, dup_args = duplicate_sql(window, region, start, end)
            for r in c.execute(dup_sql, dup_args):
                x = list(r)
                x[3] = f"{x[3]/100:.2f}"
                w.writerow(x)
                yield sio.getvalue()
                sio.seek(0)
                sio.truncate(0)

    return Response(stream_with_context(generate()), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=duplicate_alerts.csv"})
