from urllib.parse import urlencode
from flask import request, session

PAGE_SIZE = 100

PERM_RULES = {
    "uploads.upload": "merchants_add",
    "merchants.add_response": "merchants_add",
    "merchants.reject_merchant": "merchants_add",
    "merchants.unreject_merchant": "merchants_add",
    "merchants.edit_merchant": "merchants_edit",
    "merchants.link_mill": "merchants_edit",
    "merchants.unlink_mill": "merchants_edit",
    "merchants.delete_key": "merchants_delete",
    "uploads.delete_batch": "merchants_delete",
}


def can(perm: str) -> bool:
    role = request.environ.get("smart.role")
    if role == "manager":
        return True
    return role in ("mills_manager", "staff") and perm in (request.environ.get("smart.perms") or "").split(",")


def cur_gov() -> str:
    return session.get("gov", "")


def cur_month() -> str:
    return session.get("month", "")


def month_range(m: str):
    return (m + "-01", m + "-31") if m else ("", "")


def period():
    m1, m2 = month_range(cur_month())
    return request.args.get("from", "") or m1, request.args.get("to", "") or m2


def pwhere(alias: str = "t", extra=None):
    d1, d2 = period()
    w, a = [], []
    if d1:
        w.append(f"{alias}.local_date>=?")
        a.append(d1)
    if d2:
        w.append(f"{alias}.local_date<=?")
        a.append(d2)
    if cur_gov():
        w.append(f"{alias}.gov=?")
        a.append(cur_gov())
    if extra:
        w += extra
    return (" WHERE " + " AND ".join(w)) if w else "", a


def safe_next(nxt: str) -> str:
    return request.script_root + (nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")


def paged(total: int):
    page = max(1, int(request.args.get("page", 1) or 1))
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    qs = urlencode({k: v for k, v in request.args.items() if v and k != "page"})
    return page, pages, qs
