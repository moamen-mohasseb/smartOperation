"""Treasury statement of consecutive settlement periods — thin Flask adapter over smart/ layers."""
from __future__ import annotations

import io
import sqlite3
from datetime import date, timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template_string, request, send_file, session, url_for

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
    return render_template_string(
        '''<form method="post" action="{{action}}" class="fields" {% if confirm_js %}onsubmit="return confirm('تأكيد تسوية العهدة بالتاريخ المحدد؟')"{% endif %}><input type="hidden" name="csrf" value="{{token}}"><div><label>تاريخ التسوية</label><input type="date" name="settle_date" value="{{day}}" max="{{today}}" required onchange="var d=new Date(this.value);if(!isNaN(d)){document.getElementById('lm').value=d.getMonth()+1;document.getElementById('ly').value=d.getFullYear()}"></div><div><label>تسوية شهر</label><select name="label_month" id="lm">{% for i,n in months %}<option value="{{i}}" {{'selected' if i==cur.number}}>{{n}}</option>{% endfor %}</select></div><div><label>السنة</label><input type="number" name="label_year" id="ly" min="2000" max="2100" value="{{cur.year}}" required></div><div><label>ملاحظة</label><input name="note" maxlength="300"></div><div><label><input type="checkbox" name="confirm_pending" value="1"> تأكيد التسوية رغم وجود مصروفات معلقة للموظفين</label></div><div><button class="btn">{{button}}</button></div></form>''',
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
    return render_template_string(
        '''<form method="post" action="{{url_for('settlements.base')}}" class="fields"><input type="hidden" name="csrf" value="{{token}}"><div><label>أول تاريخ في الكشف</label><input type="date" name="start_date" value="{{b.start_date if b else '2026-10-25'}}" required></div><div><label>رصيد أول المدة قبل هذا التاريخ</label><input type="number" step="0.01" name="opening" value="{{b.opening if b else ''}}" required></div><div><label>أقدم شهر كشف يُعتمد عليه</label><select name="first_month_id">{% for m in months %}<option value="{{m.id}}" {{'selected' if b and m.id==b.first_month_id}}>{{m.month}}/{{m.year}}</option>{% endfor %}</select></div><div><button class="btn secondary">حفظ الضبط وإعادة حساب الأرصدة المحفوظة</button></div></form><p class="muted">الحركات المستوردة من كشوف أقدم من الشهر المحدد تبقى في قاعدة البيانات لكنها لا تدخل أي فترة، لأن تواريخها القديمة غير موثوقة.</p>''',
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
            '''<div class="card"><p>لم يُضبط بدء الكشف بعد.</p>{% if can_edit %}{{base_form|safe}}{% else %}<p class="muted">يرجى التواصل مع المدير لإعداد بداية الكشف.</p>{% endif %}</div>''',
            base_form=base_form_html(None),
            can_edit=can_edit,
        )
    cur = chain[-1]
    return page(
        "التسويات",
        '''<div class="card"><div class="actions noprint"><a class="btn" href="{{url_for('settlements.current')}}">الفترة الحالية رقم {{cur.number}}</a>{% if can_cash_edit %}<a class="btn" href="{{url_for('cash.daily_entry',year=today.year,month=today.month)}}">+ إدخال حركة</a>{% endif %}<a class="btn secondary" href="{{url_for('settlements.current_export')}}">تصدير الفترة الحالية Excel</a>{% if can_edit %}<a class="btn secondary" href="{{url_for('settlements.mark')}}">تحديد مصروف تسوية سابقة</a>{% if can_cash_edit %}<a class="btn secondary" href="{{url_for('cash.import_page')}}">استيراد Excel</a>{% endif %}{% endif %}<button class="btn secondary" onclick="window.print()">طباعة</button></div>
 <p class="muted">اختر أي تسوية سابقة أو الفترة الحالية لعرض تفاصيلها. {% if can_edit %}يمكنك إدارة التسويات من أدوات الإدارة أدناه.{% else %}هذا القسم متاح للموظفين للعرض فقط دون أي صلاحيات تعديل.{% endif %}</p>
 <div class="tablewrap"><table><thead><tr><th>الفترة</th><th>الحالة</th><th>من</th><th>إلى</th><th>رصيد أول المدة</th><th>الوارد</th><th>المنصرف من الخزينة</th><th>مصروفات المدير</th><th>مصروفات الموظفين</th><th>إجمالي المصروفات الفعلية</th><th>رصيد آخر المدة</th><th>العهد المسلّمة</th><th>المتبقي لدى الموظفين</th><th></th></tr></thead><tbody>{% for p in chain %}<tr><td><b>{{'تسوية' if p.closed else 'الفترة الحالية'}} رقم {{p.number}}</b><br><small class="muted">{{p.label}}</small></td><td>{{'مغلقة' if p.closed else 'جارية'}}</td><td>{{p.start}}</td><td>{{p.end or 'حتى الآن'}}</td><td>{{money(p.opening)}}</td><td>{{money(p.cash_in)}}</td><td>{{money(p.cash_out)}}</td><td>{{money(p.manager_out)}}</td><td>{{money(p.staff_spent)}}</td><td><b>{{money(p.actual_expenses)}}</b></td><td><b>{{money(p.closing)}}</b></td><td>{{money(p.custody_out)}}</td><td>{{money(p.staff_remaining)}}</td><td><a class="btn secondary" href="{{url_for('settlements.detail',sid=p.id) if p.closed else url_for('settlements.current')}}">عرض</a></td></tr>{% endfor %}</tbody></table></div></div>
 <div class="card"><h2>ملخص الفترة الحالية رقم {{cur.number}}</h2><div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(cur.opening)}}</b></div><div class="stat"><span>الوارد</span><b>{{money(cur.cash_in)}}</b></div><div class="stat"><span>رصيد الخزينة الحالي</span><b class="{{'negative' if cur.closing<0 else ''}}">{{money(cur.closing)}}</b></div><div class="stat"><span>إجمالي المصروفات الفعلية</span><b>{{money(cur.actual_expenses)}}</b></div></div></div>
 <div class="card"><h2>قسم المصروفات — المدير والموظفون (بدون العهدة)</h2><div class="grid"><div class="stat"><span>مصروفات المدير</span><b>{{money(cur.manager_out)}}</b></div><div class="stat"><span>مصروفات الموظفين الفعلية (معتمد + معلق)</span><b>{{money(cur.staff_spent)}}</b></div><div class="stat"><span>إجمالي المصروفات الفعلية</span><b>{{money(cur.actual_expenses)}}</b></div></div><p class="muted">لا تُضاف العهد المسلّمة إلى المصروفات الفعلية مرة ثانية؛ يُحتسب ما أنفقه الموظفون فقط، دون المصروفات المرفوضة.</p></div>
 <div class="card"><h2>قسم العهد — العهد المسلّمة والمتبقي لدى الموظفين</h2><div class="grid"><div class="stat"><span>إجمالي العهد المسلّمة</span><b>{{money(cur.custody_out)}}</b></div><div class="stat"><span>المتبقي لدى الموظفين</span><b>{{money(cur.staff_remaining)}}</b></div></div><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>العهد المسلّمة</th><th>المصروف</th><th>المرتجع</th><th>المتبقي لدى الموظف</th></tr></thead><tbody>{% for b in cur.staff.balances %}<tr><td>{{b.name}}</td><td>{{egp(b.handed)}}</td><td>{{egp(b.spent)}}</td><td>{{egp(b.returned)}}</td><td><b>{{egp(b.remaining)}}</b></td></tr>{% else %}<tr><td colspan="5">لا توجد عهد مسجلة.</td></tr>{% endfor %}</tbody></table></div></div>
 {% if can_edit %}<div class="card noprint"><h2>إدارة التسوية الحالية</h2>{{settle_html|safe}}</div><div class="card noprint"><h2>ضبط بداية الكشف</h2>{{base_form|safe}}</div>{% endif %}''',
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
        '''<div class="card"><p>اختر المصروف الذي تمت عنده تسوية العهدة. تاريخ هذا المصروف الفعلي هو تاريخ التسوية، وكل ما بعده حتى التسوية التالية يقع تحت التسوية التالية.</p><form method="get" class="fields noprint"><div><label>من تاريخ</label><input type="date" name="from" value="{{d_from}}"></div><div><label>إلى تاريخ</label><input type="date" name="to" value="{{d_to}}"></div><div><label>بحث (بيان / مستفيد / تصنيف)</label><input name="q" value="{{q}}"></div><div><button class="btn">عرض</button> <a class="btn secondary" href="{{url_for('settlements.home')}}">رجوع</a></div></form></div>
 <div class="card"><div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>رقم الإذن</th><th>البيان</th><th>التصنيف</th><th>المستفيد</th><th>المنصرف</th><th></th></tr></thead><tbody>{% for e in entries %}<tr><td>{{e.entry_date}}</td><td>{{e.voucher}}</td><td>{{e.description}}</td><td>{{e.category}}</td><td>{{e.payee}}</td><td>{{money(e.cash_out)}}</td><td>{% if e.id in marked %}<b>نقطة تسوية</b>{% else %}<a class="btn secondary" href="{{url_for('settlements.mark_confirm',entry_id=e.id)}}">اختيار</a>{% endif %}</td></tr>{% else %}<tr><td colspan="7">لا توجد مصروفات في هذه المدة.</td></tr>{% endfor %}</tbody></table></div></div>''',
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
        '''<div class="card"><h2>المصروف المختار</h2><p>{{e.entry_date}} — {{e.description}} — {{money(e.cash_out)}} {% if e.payee %}— {{e.payee}}{% endif %}</p>{% if e.warning %}<div class="alert">{{e.warning}} — تأكد من التاريخ أدناه.</div>{% endif %}</div>
 <div class="card"><h2>الفترة التي ستُقفل بهذه التسوية</h2><p class="muted">من {{('بعد '+prev) if prev else 'بداية الكشف'}} إلى {{day}} (شاملة)</p><div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(opening)}}</b></div><div class="stat"><span>الوارد</span><b>{{money(t.cash_in)}}</b></div><div class="stat"><span>المنصرف</span><b>{{money(t.cash_out)}}</b></div><div class="stat"><span>رصيد آخر المدة</span><b>{{money(opening+t.cash_in-t.cash_out)}}</b></div></div></div>
 <div class="card">{{form|safe}}<p><a class="btn secondary" href="{{url_for('settlements.mark')}}">رجوع</a></p></div>''',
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
        '''<div class="card"><h2>{{heading}}</h2><p class="muted">من {{p.start}} إلى {{p.end or 'اليوم (فترة مفتوحة)'}}{% if p.closed %} — مغلقة{% else %} — جارية{% endif %}</p><div class="actions noprint"><a class="btn secondary" href="{{url_for('settlements.home')}}">كل الفترات</a><a class="btn" href="{{export_url}}">تصدير Excel</a>{% if can_cash_edit %}<a class="btn secondary" href="{{url_for('cash.daily_entry',year=today.year,month=today.month)}}">+ إدخال حركة</a>{% endif %}<button class="btn secondary" onclick="window.print()">طباعة</button>{% if p.closed and can_edit %}<form method="post" action="{{url_for('settlements.delete',sid=p.id)}}" style="display:inline" onsubmit="return confirm('حذف نقطة التسوية فقط؟ لا تتغير حركات الخزينة، وتُعاد أرصدة الفترات التالية.')"><input type="hidden" name="csrf" value="{{token}}"><button class="btn secondary">حذف التسوية</button></form>{% endif %}</div></div>
 {% if p.drift %}<div class="alert">تغيّرت حركات الخزينة بعد حفظ هذه التسوية: الرصيد المحفوظ {{money(p.closing)}} والمحسوب الآن {{money(p.live_closing)}}. لم يُعدَّل أي رصيد محفوظ.</div>{% endif %}
 <div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(p.opening)}}</b></div><div class="stat"><span>إجمالي الوارد</span><b>{{money(p.cash_in)}}</b></div><div class="stat"><span>إجمالي المنصرف</span><b>{{money(p.cash_out)}}</b></div><div class="stat"><span>رصيد آخر المدة</span><b class="{{'negative' if p.closing<0 else ''}}">{{money(p.closing)}}</b></div></div>
 <div class="card"><p>المنصرف = مصروفات المدير <b>{{money(p.manager_out)}}</b> + عهد مسلّمة للموظفين <b>{{money(p.custody_out)}}</b>. ما أنفقه الموظفون فعليًا من العهد يظهر أدناه منفصلًا ولا يُحتسب مرة ثانية في المنصرف.</p></div>
 <div class="card"><h2>حركات الفترة ({{rows|length}})</h2><div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>رقم الإذن</th><th>البيان</th><th>البند</th><th>المستلم</th><th>الجهة</th><th>وارد</th><th>منصرف</th><th>الرصيد</th><th class="noprint"></th></tr></thead><tbody><tr><td colspan="8">رصيد أول المدة</td><td>{{money(p.opening)}}</td><td class="noprint"></td></tr>{% for e,b in rows %}<tr><td>{{e.entry_date}}</td><td>{{e.voucher}}</td><td>{{e.description}}</td><td>{{e.category}}</td><td>{{e.payee or '—'}}</td><td>{{'موظف (عهدة)' if (e.id in linked or e.category=='عهدة') else ('—' if not e.cash_out else 'المدير')}}</td><td>{{money(e.cash_in) if e.cash_in else '—'}}</td><td>{{money(e.cash_out) if e.cash_out else '—'}}</td><td class="{{'negative' if b<0 else ''}}">{{money(b)}}</td><td class="noprint"><a href="{{url_for('cash.detail_page',entry_id=e.id)}}">تفاصيل</a>{% if can_cash_edit %} · <a href="{{url_for('cash.edit_page',entry_id=e.id)}}">تعديل</a>{% endif %}</td></tr>{% else %}<tr><td colspan="10">لا توجد حركات في هذه الفترة.</td></tr>{% endfor %}</tbody></table></div></div>
 <div class="card"><h2>مصروفات الموظفين الفعلية (منفصلة عن مصروفات المدير)</h2><div class="grid"><div class="stat"><span>معتمد</span><b>{{egp(s.totals.approved)}}</b></div><div class="stat"><span>معلق</span><b>{{egp(s.totals.pending)}}</b></div><div class="stat"><span>مرفوض</span><b>{{egp(s.totals.rejected)}}</b></div><div class="stat"><span>مرتجع</span><b>{{egp(s.totals.returned)}}</b></div></div><p class="muted">الأجزاء المسجلة على أكثر من عهدة للعملية نفسها تظهر مجمعة في صف واحد.</p><div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>الموظف</th><th>المستفيد</th><th>البند</th><th>البيان</th><th>المبلغ</th><th>الحالة</th>{% if is_manager %}<th class="noprint">تعديل التاريخ</th>{% endif %}</tr></thead><tbody>{% for x in grouped_spending %}<tr><td>{{x.spend_date}}</td><td>{{x.employee}}</td><td>{{x.payee}}</td><td>{{x.category}}</td><td>{{x.description}}</td><td>{{egp(x.amount_cents)}}{% if x.parts|length > 1 %}<br><small class="muted">{% for part in x.parts %}{{egp(part)}}{{ ' + ' if not loop.last else '' }}{% endfor %}</small>{% endif %}</td><td>{{status[x.status]}}</td>{% if is_manager %}<td class="noprint"><details><summary class="btn secondary">تحديث التاريخ</summary><form method="post" action="{{url_for('settlements.update_spending_date',spend_id=x.id)}}"><input type="hidden" name="csrf" value="{{token}}"><input type="hidden" name="spend_ids" value="{{x.ids|join(',')}}"><input type="hidden" name="return_sid" value="{{p.id if p.closed else ''}}"><input type="date" name="spend_date" value="{{x.spend_date}}" required><button class="btn">حفظ التاريخ</button></form></details></td>{% endif %}</tr>{% else %}<tr><td colspan="{{8 if is_manager else 7}}">لا توجد.</td></tr>{% endfor %}</tbody></table></div></div>
 <div class="card"><h2>رصيد العهدة لكل موظف حتى نهاية الفترة</h2><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>المسلّم</th><th>المصروف</th><th>المرتجع</th><th>المتبقي</th></tr></thead><tbody>{% for b in s.balances %}<tr><td>{{b.name}}</td><td>{{egp(b.handed)}}</td><td>{{egp(b.spent)}}</td><td>{{egp(b.returned)}}</td><td><b>{{egp(b.remaining)}}</b></td></tr>{% else %}<tr><td colspan="5">لا توجد عهد.</td></tr>{% endfor %}</tbody></table></div></div>
 {% if not p.closed and can_edit %}<div class="card noprint"><h2>تسوية العهدة</h2>{{settle_html|safe}}</div>{% endif %}''',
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
