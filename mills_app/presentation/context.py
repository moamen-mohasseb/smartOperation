import calendar
import re
from datetime import date
from flask import request, session

from mills_app.infrastructure.db import conn

DEFAULT_REGION = "الأقصر"
CODE_FIELDS = (
    ("terminal_id", "رقم الجهاز / كود المطحن"),
    ("refnum", "رقم المرجع (RRN)"),
    ("transaction_key", "مفتاح العملية"),
    ("masked_pan", "رقم البطاقة المقنّع"),
)


def is_luxor_staff() -> bool:
    return request.environ.get("smart.role") == "staff"


def can(perm: str) -> bool:
    role = request.environ.get("smart.role")
    if role == "manager":
        return True
    return role == "mills_manager" and perm in (request.environ.get("smart.perms") or "").split(",")


def deny():
    return ("ليست لديك صلاحية لتنفيذ هذا الإجراء", 403)


def current_region() -> str:
    if is_luxor_staff():
        return "الأقصر"
    return session.get("selected_region", "الكل" if request.environ.get("smart.role") == "mills_manager" else DEFAULT_REGION)


def selected_month() -> str:
    value = session.get("selected_month", date.today().strftime("%Y-%m"))
    return value if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value) else date.today().strftime("%Y-%m")


def region_filter(alias: str = "m"):
    region = current_region()
    return ("", []) if region == "الكل" else (f"{alias}.region=?", [region])


def month_range():
    month = selected_month()
    year, mon = map(int, month.split("-"))
    start = f"{month}-01"
    end = f"{month}-{calendar.monthrange(year, mon)[1]:02d}"
    if month == date.today().strftime("%Y-%m"):
        rf, ra = region_filter()
        where = " WHERE t.transaction_day>=? AND t.transaction_day<=?" + (" AND " + rf if rf else "")
        with conn() as c:
            last = c.execute(
                "SELECT MAX(t.transaction_day) FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id" + where,
                [start, min(end, date.today().isoformat())] + ra,
            ).fetchone()[0]
        end = last or min(end, date.today().isoformat())
    return start, end


def params() -> dict:
    a = request.args
    start, end = month_range()
    return {
        "date_from": max(start, a.get("date_from") or start),
        "date_to": min(end, a.get("date_to") or end),
        "terminal": a.get("terminal", "").strip(),
        "pan": a.get("pan", "").strip(),
        "status": a.get("status", ""),
        "amount_min": a.get("amount_min", ""),
        "amount_max": a.get("amount_max", ""),
        "search": a.get("search", "").strip(),
    }


def cleanup_filter(form):
    field = form.get("field", "terminal_id")
    mode = form.get("mode", "exact")
    code = (form.get("code") or "").strip()
    if field not in dict(CODE_FIELDS):
        return None, "حقل غير صالح."
    if mode not in ("exact", "prefix"):
        return None, "طريقة المطابقة غير صالحة."
    if not code or len(code) > 60:
        return None, "اكتب الكود (حتى 60 حرفًا)."
    if field == "terminal_id":
        code = code.upper()
    if mode == "prefix" and len(code) < 2:
        return None, "البادئة قصيرة؛ اكتب حرفين على الأقل لتجنب حذف واسع."
    d1 = (form.get("date_from") or "").strip()
    d2 = (form.get("date_to") or "").strip()
    for d in (d1, d2):
        if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            return None, "تاريخ غير صالح."
    col = "t." + field
    if mode == "exact":
        w, a = [col + "=?"], [code]
    else:
        w, a = [col + ">=?", col + "<?"], [code, code[:-1] + chr(ord(code[-1]) + 1)]
    if d1:
        w.append("t.transaction_day>=?")
        a.append(d1)
    if d2:
        w.append("t.transaction_day<=?")
        a.append(d2)
    return {"field": field, "mode": mode, "code": code, "date_from": d1, "date_to": d2, "where": " AND ".join(w), "args": a}, ""
