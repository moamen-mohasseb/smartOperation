"""Treasury statement of consecutive settlement periods — thin Flask adapter over smart/ layers."""
from __future__ import annotations

import io
import sqlite3
from datetime import date, timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, session, url_for

from acl import manager_like
from cash_routes import MONTHS, fmoney
from smart.application.settlements.use_cases import (
    CloseSettlementCommand,
    build_period_chain as _uc_build_chain,
    build_staff_report as _uc_build_staff_report,
    refresh_all_snapshots as _uc_refresh_snapshots,
)
from smart.bootstrap import AppContainer, build_container
from smart.domain.errors import DomainError
from smart.domain.settlements.rules import (
    calculate_cash_totals,
    day_after,
    day_before,
    group_spending,
    merge_employee_balances,
    parse_iso_date,
)
from smart.domain.text import AR_FOLD, norm_name
from smart.infrastructure.db.sqlite_uow import (
    SQLiteCashReadRepo,
    SQLiteCustodyRepo,
    SQLiteSettlementRepo,
    open_sqlite,
)
from smart.interfaces.web.csrf import get_csrf_token, require_csrf_token
from smart.interfaces.web.error_handlers import current_actor, domain_error_status

bp = Blueprint("settlements", __name__, url_prefix="/cash/settlements")
DB = None
page = None
CONTAINER: AppContainer | None = None
CSRF_SESSION_KEY = "settle_csrf"

STATUS = {"pending": "معلق", "approved": "معتمد", "rejected": "مرفوض"}
DEFAULT_START = "2026-10-25"
SNAPSHOT_COLUMNS = (
    ("period_start", "TEXT"),
    ("opening", "REAL"),
    ("cash_in", "REAL"),
    ("manager_out", "REAL"),
    ("custody_out", "REAL"),
    ("closing", "REAL"),
)

# Compatibility alias (fixes the previous NameError bug where grouped_spending read `rows`).
grouped_spending = group_spending


def _container() -> AppContainer:
    if CONTAINER is None:
        return build_container(DB)
    return CONTAINER


def db():
    return open_sqlite(DB, timeout_seconds=30)


def setup(database, render):
    global DB, page, CONTAINER
    DB = database
    page = render
    CONTAINER = build_container(database)
    with db() as c:
        c.executescript(
            """CREATE TABLE IF NOT EXISTS custody_settlements(
                   id INTEGER PRIMARY KEY,
                   settle_date TEXT NOT NULL,
                   cash_entry_id INTEGER,
                   label_year INTEGER NOT NULL,
                   label_month INTEGER NOT NULL,
                   note TEXT NOT NULL DEFAULT '',
                   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                   created_by TEXT NOT NULL DEFAULT ''
               );
               CREATE UNIQUE INDEX IF NOT EXISTS idx_custody_settlements_date ON custody_settlements(settle_date);
               CREATE TABLE IF NOT EXISTS cash_period_base(
                   id INTEGER PRIMARY KEY CHECK(id=1),
                   start_date TEXT NOT NULL,
                   opening REAL NOT NULL,
                   first_month_id INTEGER NOT NULL,
                   note TEXT NOT NULL DEFAULT ''
               );"""
        )
        have = {r["name"] for r in c.execute("PRAGMA table_info(custody_settlements)")}
        for name, kind in SNAPSHOT_COLUMNS:
            if name not in have:
                c.execute(f"ALTER TABLE custody_settlements ADD COLUMN {name} {kind}")
        try:
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_custody_settlements_label "
                "ON custody_settlements(label_year, label_month)"
            )
        except sqlite3.IntegrityError:
            pass
        try:
            if not c.execute("SELECT 1 FROM cash_period_base").fetchone():
                m = c.execute("SELECT * FROM cash_months WHERE year=2026 AND month=11").fetchone()
                if m:
                    c.execute(
                        "INSERT INTO cash_period_base(id, start_date, opening, first_month_id, note) "
                        "VALUES(1, ?, ?, ?, ?)",
                        (DEFAULT_START, m["opening"], m["id"], "بداية الكشف: رصيد أول مدة نوفمبر 2026"),
                    )
            refresh_snapshots(c, only_missing=True)
        except sqlite3.OperationalError:
            pass
        c.commit()


def _perms() -> set[str]:
    if hasattr(g, "section_perms"):
        return set(getattr(g, "section_perms") or ())
    if session.get("role") == "manager":
        return {"settlements_view", "settlements_edit", "cash_view", "cash_edit"}
    return set()


def manager():
    if not manager_like():
        abort(403)


def viewer():
    if not manager_like() and not getattr(g, "staff_settlement_view", False):
        abort(403)


def token() -> str:
    return get_csrf_token(CSRF_SESSION_KEY)


def check_token() -> None:
    require_csrf_token(session_key=CSRF_SESSION_KEY, form_field="csrf", fallback_fields=("csrf_token",))


def egp(cents) -> str:
    return f"{(cents or 0) / 100:,.2f}"


def iso(v) -> str | None:
    return parse_iso_date(v)


def label_text(y: int, m: int) -> str:
    return f"{MONTHS[m - 1]} {y}"


# ---------- Compatibility wrappers for external callers (a.py, mobile.py, etc.) ----------
class _ConnUoWAdapter:
    """Wraps an existing sqlite3.Connection so legacy callers keep working."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.settlements = SQLiteSettlementRepo(conn)
        self.cash = SQLiteCashReadRepo(conn)
        self.custody = SQLiteCustodyRepo(conn)


def base_row(c):
    return c.execute("SELECT * FROM cash_period_base WHERE id=1").fetchone()


def entries_between(c, base, prev_end, end):
    return SQLiteCashReadRepo(c).entries_between(
        int(base["first_month_id"]), str(base["start_date"]), prev_end, end
    )


def cash_totals(c, entries):
    linked = SQLiteCustodyRepo(c).linked_cash_entry_ids()
    totals = calculate_cash_totals(entries, linked)
    return {
        "cash_in": totals.cash_in,
        "cash_out": totals.cash_out,
        "custody_out": totals.custody_out,
        "manager_out": totals.manager_out,
    }


def refresh_snapshots(c, only_missing: bool = False, from_date: str | None = None):
    _uc_refresh_snapshots(_ConnUoWAdapter(c), only_missing=only_missing, from_date=from_date)


def employee_balances(c, end):
    names, handed, spent, returned = SQLiteCustodyRepo(c).employee_totals(end)
    return merge_employee_balances(names, handed, spent, returned)


def staff_report(c, start, end):
    return _uc_build_staff_report(_ConnUoWAdapter(c), start, end)


def build_chain(c):
    return _uc_build_chain(_ConnUoWAdapter(c), _container().clock)


def form_ints() -> tuple[int, int]:
    try:
        return int(request.form.get("label_year", "")), int(request.form.get("label_month", ""))
    except ValueError:
        return 0, 0


def month_redirect(year: int, month: int):
    container = _container()
    with container.uow_factory() as uow:
        chain = _uc_build_chain(uow, container.clock)
        if not chain:
            return None
        base = uow.settlements.get_base()
        for p in chain:
            if p["closed"] and (p["year"], p["number"]) == (year, month):
                return redirect(url_for("settlements.detail", sid=p["id"]))
        cur = chain[-1]
        if (cur["year"], cur["number"]) == (year, month):
            return redirect(url_for("settlements.current"))
        if base is not None:
            first_ym = uow.cash.get_month_ym(base.first_month_id)
            if first_ym and (year, month) < first_ym:
                flash(
                    "الفترات السابقة على " + base.start_date + " مخفية من الكشف (محفوظة في قاعدة البيانات دون تغيير)."
                )
                return redirect(url_for("settlements.home"))
    return None


def settle_form_html(cur, today, action=None, day=None, entry_id=None):
    return render_template(
        'settlements/settle_form_html.html',
        action=action or url_for("settlements.settle"),
        day=day or today.isoformat(),
        today=today.isoformat(),
        cur=cur,
        token=token(),
        months=list(enumerate(MONTHS, 1)),
        confirm_js=entry_id is None,
        button="تسوية العهدة" if entry_id is None else "اعتماد نقطة التسوية",
    )


def base_form_html(base):
    with _container().uow_factory() as uow:
        months = uow.cash.list_months()
    return render_template(
        'settlements/base_form_html.html',
        b=base,
        months=months,
        token=token(),
    )


# ---------- Routes ----------
@bp.route("/")
def home():
    viewer()
    container = _container()
    today = container.clock.today()
    perms = _perms()
    can_edit = "settlements_edit" in perms
    can_cash_edit = "cash_edit" in perms
    with container.uow_factory() as uow:
        chain = _uc_build_chain(uow, container.clock)
        base = uow.settlements.get_base()
    if not chain:
        return page(
            "كشف فترات التسوية",
            'settlements/home_2.html',
            base_form=base_form_html(None),
            can_edit=can_edit,
        )
    cur = chain[-1]
    return page(
        "التسويات",
        'settlements/home.html',
        chain=chain,
        cur=cur,
        today=today,
        money=fmoney,
        egp=egp,
        months=list(enumerate(MONTHS, 1)),
        settle_html=settle_form_html(cur, today),
        base_form=base_form_html(base),
        can_edit=can_edit,
        can_cash_edit=can_cash_edit,
    )


@bp.route("/base", methods=["POST"])
def base():
    manager()
    check_token()
    try:
        opening = round(float(request.form.get("opening", "")), 2)
        first = int(request.form.get("first_month_id", ""))
    except ValueError:
        abort(400)
    try:
        _container().set_period_base.execute(
            current_actor(), request.form.get("start_date"), opening, first
        )
    except DomainError as exc:
        abort(domain_error_status(exc))
    flash("تم ضبط بداية الكشف وإعادة حساب أرصدة التسويات المحفوظة.")
    return redirect(url_for("settlements.home"))


@bp.route("/period")
def period():
    viewer()
    try:
        year = int(request.args.get("year", ""))
        month = int(request.args.get("month", ""))
    except ValueError:
        abort(400)
    if not 2000 <= year <= 2100 or not 1 <= month <= 12:
        abort(400)
    r = month_redirect(year, month)
    if r:
        return r
    flash("لا توجد تسوية مسجلة لشهر " + label_text(year, month) + ".")
    return redirect(url_for("settlements.home"))


@bp.route("/settle", methods=["POST"])
def settle():
    manager()
    check_token()
    ly, lm = form_ints()
    cmd = CloseSettlementCommand(
        settle_date=request.form.get("settle_date"),
        label_year=ly,
        label_month=lm,
        note=request.form.get("note", ""),
        confirm_pending=request.form.get("confirm_pending") == "1",
        must_follow_last=True,
    )
    try:
        result = _container().close_settlement.execute(current_actor(), cmd)
    except DomainError as exc:
        if domain_error_status(exc) == 403:
            abort(403)
        flash(exc.message)
        return redirect(url_for("settlements.home"))
    flash(
        f"تمت تسوية العهدة رقم {result.label_month} ({label_text(result.label_year, result.label_month)}) "
        f"بتاريخ {result.settle_date} وتم ترحيل رصيدها للفترة التالية."
    )
    return redirect(url_for("settlements.home"))


@bp.route("/mark")
def mark():
    manager()
    container = _container()
    today = container.clock.today()
    d_from = iso(request.args.get("from")) or (today - timedelta(days=60)).isoformat()
    d_to = iso(request.args.get("to")) or today.isoformat()
    q = request.args.get("q", "").strip()
    with container.uow_factory() as uow:
        base_obj = uow.settlements.get_base()
        floor = base_obj.first_month_id if base_obj else 0
        entries = uow.cash.search_outgoing_entries(floor, d_from, d_to, q)
        marked = uow.settlements.marked_cash_entry_ids()
    return page(
        "تحديد مصروف التسوية",
        'settlements/mark.html',
        entries=entries,
        marked=marked,
        d_from=d_from,
        d_to=d_to,
        q=q,
        money=fmoney,
    )


@bp.route("/mark/<int:entry_id>", methods=["GET", "POST"])
def mark_confirm(entry_id: int):
    manager()
    container = _container()
    if request.method == "POST":
        check_token()
        ly, lm = form_ints()
        cmd = CloseSettlementCommand(
            settle_date=request.form.get("settle_date"),
            label_year=ly,
            label_month=lm,
            note=request.form.get("note", ""),
            confirm_pending=request.form.get("confirm_pending") == "1",
            cash_entry_id=entry_id,
            must_follow_last=False,
        )
        try:
            result = container.close_settlement.execute(current_actor(), cmd)
        except DomainError as exc:
            status = domain_error_status(exc)
            if status in (403, 404):
                abort(status)
            flash(exc.message)
            return redirect(url_for("settlements.mark_confirm", entry_id=entry_id))
        flash(
            f"تم تسجيل تسوية العهدة رقم {result.label_month} ({label_text(result.label_year, result.label_month)}) "
            f"بتاريخ {result.settle_date}"
        )
        return redirect(url_for("settlements.home"))

    with container.uow_factory() as uow:
        base_obj = uow.settlements.get_base()
        chain = _uc_build_chain(uow, container.clock)
        if not base_obj or not chain:
            abort(400)
        e = uow.cash.get_entry(entry_id)
        if not e or float(e["cash_out"] or 0) <= 0 or e["month_id"] < base_obj.first_month_id:
            abort(404)
        day = iso(e["entry_date"]) or container.clock.today().isoformat()
        prev = uow.settlements.last_date_before(day)
        ents = uow.cash.entries_between(base_obj.first_month_id, base_obj.start_date, prev, day)
        t_obj = calculate_cash_totals(ents, uow.custody.linked_cash_entry_ids())
        opening = base_obj.opening if not prev else (uow.settlements.closing_for_date(prev) or 0.0)
    t = {
        "cash_in": t_obj.cash_in,
        "cash_out": t_obj.cash_out,
        "custody_out": t_obj.custody_out,
        "manager_out": t_obj.manager_out,
    }
    y, m = int(day[:4]), int(day[5:7])
    return page(
        "تأكيد نقطة التسوية",
        'settlements/mark_confirm.html',
        e=e,
        day=day,
        prev=prev,
        t=t,
        opening=opening,
        money=fmoney,
        form=settle_form_html(
            {"number": m, "year": y},
            container.clock.today(),
            action=url_for("settlements.mark_confirm", entry_id=entry_id),
            day=day,
            entry_id=entry_id,
        ),
    )


def linked_ids() -> set[int]:
    with _container().uow_factory() as uow:
        return uow.custody.linked_cash_entry_ids()


def render_period(p, export_url):
    title = ("تسوية رقم %d — %s" if p["closed"] else "الفترة الجارية رقم %d — %s") % (p["number"], p["label"])
    balance = p["opening"]
    rows = []
    for e in p["entries"]:
        balance = round(balance + e["cash_in"] - e["cash_out"], 2)
        rows.append((e, balance))
    perms = _perms()
    can_edit = "settlements_edit" in perms
    can_cash_edit = "cash_edit" in perms
    return page(
        title,
        'settlements/render_period.html',
        p=p,
        heading=title,
        rows=rows,
        s=p["staff"],
        grouped_spending=p["staff"]["spending_grouped"],
        is_manager=session.get("role") == "manager",
        can_edit=can_edit,
        can_cash_edit=can_cash_edit,
        export_url=export_url,
        today=_container().clock.today(),
        money=fmoney,
        egp=egp,
        status=STATUS,
        token=token(),
        linked=linked_ids(),
        settle_html=settle_form_html(p, _container().clock.today()) if not p["closed"] else "",
    )


def chain_period(sid):
    container = _container()
    with container.uow_factory() as uow:
        chain = _uc_build_chain(uow, container.clock)
    if not chain:
        abort(404)
    if sid is None:
        return chain[-1]
    for p in chain:
        if p["id"] == sid:
            return p
    abort(404)


@bp.route("/<int:sid>")
def detail(sid: int):
    viewer()
    return render_period(chain_period(sid), url_for("settlements.export", sid=sid))


@bp.route("/current")
def current():
    viewer()
    return render_period(chain_period(None), url_for("settlements.current_export"))


@bp.route("/spending/<int:spend_id>/date", methods=["POST"])
def update_spending_date(spend_id: int):
    manager()
    check_token()
    raw_ids = request.form.get("spend_ids", "")
    ids: list[int] = []
    for part in raw_ids.split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    if not ids:
        ids = [spend_id]
    try:
        _container().update_spending_date.execute(
            current_actor(), ids, request.form.get("spend_date")
        )
        flash("تم تحديث تاريخ المصروف بنجاح.")
    except DomainError as exc:
        status = domain_error_status(exc)
        if status in (403, 404):
            abort(status)
        flash(exc.message)
    return_sid = request.form.get("return_sid", "").strip()
    if return_sid.isdigit():
        return redirect(url_for("settlements.detail", sid=int(return_sid)))
    return redirect(url_for("settlements.current"))


def xlsx_response(name, p):
    from openpyxl import Workbook

    s = p["staff"]
    wb = Workbook()
    ws = wb.active
    ws.title = "ملخص"
    ws.sheet_view.rightToLeft = True
    ws.append([("تسوية رقم %d" % p["number"]) if p["closed"] else ("الفترة الجارية رقم %d" % p["number"]), p["label"]])
    ws.append(["من", p["start"], "إلى", p["end"] or "مفتوحة"])
    ws.append([])
    for k, v in (
        ("رصيد أول المدة", p["opening"]),
        ("إجمالي الوارد", p["cash_in"]),
        ("إجمالي المنصرف", p["cash_out"]),
        ("منه: مصروفات المدير", p["manager_out"]),
        ("منه: عهد الموظفين", p["custody_out"]),
        ("رصيد آخر المدة", p["closing"]),
        ("مصروفات المدير", p["manager_out"]),
        ("مصروفات الموظفين (معتمد + معلق)", p["staff_spent"]),
        ("إجمالي المصروفات الفعلية", p["actual_expenses"]),
        ("المتبقي لدى الموظفين", p["staff_remaining"]),
        ("مصروفات الموظفين الفعلية معتمدة", s["totals"]["approved"] / 100),
        ("مصروفات الموظفين الفعلية معلقة", s["totals"]["pending"] / 100),
    ):
        ws.append([k, v])
    w = wb.create_sheet("الحركات")
    w.sheet_view.rightToLeft = True
    w.append(["التاريخ", "رقم الإذن", "البيان", "البند", "المستلم", "وارد", "منصرف", "الرصيد"])
    bal = p["opening"]
    for e in p["entries"]:
        bal = round(bal + e["cash_in"] - e["cash_out"], 2)
        w.append([e["entry_date"], e["voucher"], e["description"], e["category"], e["payee"], e["cash_in"], e["cash_out"], bal])
    w = wb.create_sheet("مصروفات الموظفين")
    w.sheet_view.rightToLeft = True
    w.append(["التاريخ", "الموظف", "المستفيد", "البند", "البيان", "المبلغ", "الحالة"])
    for x in s["spending_grouped"]:
        w.append([x["spend_date"], x["employee"], x["payee"], x["category"], x["description"], x["amount_cents"] / 100, STATUS[x["status"]]])
    w = wb.create_sheet("أرصدة الموظفين")
    w.sheet_view.rightToLeft = True
    w.append(["الموظف", "المسلّم", "المصروف", "المرتجع", "المتبقي"])
    for b in s["balances"]:
        w.append([b["name"], b["handed"] / 100, b["spent"] / 100, b["returned"] / 100, b["remaining"] / 100])
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(
        out,
        as_attachment=True,
        download_name=name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.route("/<int:sid>.xlsx")
def export(sid: int):
    viewer()
    p = chain_period(sid)
    return xlsx_response(f"settlement_{p['year']}-{p['number']:02d}.xlsx", p)


@bp.route("/current.xlsx")
def current_export():
    viewer()
    p = chain_period(None)
    return xlsx_response(f"current_period_{p['year']}-{p['number']:02d}.xlsx", p)


@bp.route("/<int:sid>/delete", methods=["POST"])
def delete(sid: int):
    manager()
    check_token()
    try:
        _container().delete_settlement.execute(current_actor(), sid)
    except DomainError as exc:
        abort(domain_error_status(exc))
    flash("تم حذف نقطة التسوية فقط؛ لم تتغير حركات الخزينة، وأُعيد ترحيل أرصدة الفترات التالية.")
    return redirect(url_for("settlements.home"))
