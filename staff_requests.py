"""Read-only staff cash views and manager-reviewed employee requests — thin Flask adapter."""
from __future__ import annotations

import sqlite3
from datetime import date

from flask import Blueprint, abort, flash, redirect, request, session, url_for

from acl import manager_like
from allowances import employee_balance, select_employee, summary
from smart.bootstrap import AppContainer, build_container
from smart.domain.errors import DomainError
from smart.domain.money import Money
from smart.infrastructure.db.cash_ops_repos import ensure_cancellation_schema
from smart.infrastructure.db.sqlite_uow import open_sqlite
from smart.interfaces.web.csrf import get_csrf_token, require_csrf_token
from smart.interfaces.web.error_handlers import current_actor, domain_error_status

bp = Blueprint("staff_requests", __name__, url_prefix="/staff-cash")
DB = None
page = None
CONTAINER: AppContainer | None = None
CSRF_SESSION_KEY = "staff_cash_csrf"


def _container() -> AppContainer:
    if CONTAINER is None:
        return build_container(DB)
    return CONTAINER


def db():
    conn = open_sqlite(DB, timeout_seconds=20)
    conn.isolation_level = None
    return conn


def setup(database, render):
    global DB, page, CONTAINER
    DB = database
    page = render
    CONTAINER = build_container(database)
    with db() as c:
        c.executescript(
            """CREATE TABLE IF NOT EXISTS staff_cash_requests(
                id INTEGER PRIMARY KEY,
                employee_id INTEGER NOT NULL REFERENCES employees(id),
                kind TEXT NOT NULL CHECK(kind IN ('advance','review')),
                spending_id INTEGER REFERENCES staff_spending(id),
                amount_cents INTEGER NOT NULL DEFAULT 0,
                purpose TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                decided_at TEXT,
                decided_by TEXT,
                manager_note TEXT NOT NULL DEFAULT '',
                advance_id INTEGER REFERENCES staff_advances(id)
            );
            CREATE INDEX IF NOT EXISTS ix_staff_cash_requests_employee ON staff_cash_requests(employee_id,status);"""
        )
        columns = {r["name"] for r in c.execute("PRAGMA table_info(staff_cash_requests)")}
        if "cash_entry_id" not in columns:
            c.execute("ALTER TABLE staff_cash_requests ADD COLUMN cash_entry_id INTEGER REFERENCES cash_entries(id)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_staff_cash_requests_cash_entry ON staff_cash_requests(cash_entry_id)")
        columns = {r["name"] for r in c.execute("PRAGMA table_info(staff_cash_requests)")}
        for name, kind in (
            ("target_type", "TEXT NOT NULL DEFAULT ''"),
            ("target_id", "INTEGER"),
            ("target_snapshot", "TEXT NOT NULL DEFAULT '{}'"),
            ("decision_action", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                c.execute(f"ALTER TABLE staff_cash_requests ADD COLUMN {name} {kind}")
        c.execute(
            "UPDATE staff_cash_requests SET target_type=CASE WHEN cash_entry_id IS NOT NULL THEN 'cash' WHEN spending_id IS NOT NULL THEN 'spending' ELSE target_type END WHERE target_type=''"
        )
        c.execute("UPDATE staff_cash_requests SET target_id=COALESCE(target_id,cash_entry_id,spending_id)")
        c.executescript(
            """CREATE TABLE IF NOT EXISTS staff_cash_review_log(
                id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL, target_type TEXT NOT NULL,
                target_id INTEGER, action TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '',
                before_json TEXT NOT NULL DEFAULT '{}', after_json TEXT NOT NULL DEFAULT '{}',
                note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS ix_staff_cash_review_log_request ON staff_cash_review_log(request_id,id);"""
        )
        ensure_cancellation_schema(c)


def pending_counts(c):
    requests_count = c.execute("SELECT COUNT(*) n FROM staff_cash_requests WHERE status='pending'").fetchone()["n"]
    spending_count = c.execute("SELECT COUNT(*) n FROM staff_spending WHERE status='pending'").fetchone()["n"]
    return requests_count, spending_count


@bp.app_context_processor
def inject_pending_count():
    def pending_staff_count():
        if not manager_like() or not DB:
            return 0
        try:
            with open_sqlite(DB, timeout_seconds=10) as c:
                return sum(pending_counts(c))
        except sqlite3.Error:
            return 0

    return {"pending_staff_count": pending_staff_count}


def role():
    value = session.get("role")
    if value == "mills_manager":
        value = "manager"
    if value not in ("staff", "manager"):
        abort(403)
    return value


def csrf() -> str:
    return get_csrf_token(CSRF_SESSION_KEY)


def check_post() -> None:
    require_csrf_token(session_key=CSRF_SESSION_KEY, form_field="csrf", fallback_fields=("csrf_token",))


def current(c):
    if role() != "staff":
        abort(403)
    return select_employee(c)


def period():
    now = date.today()
    try:
        y = int(request.values.get("year", now.year))
        m = int(request.values.get("month", now.month))
    except ValueError:
        abort(400)
    if y < 2000 or y > 2100 or m < 1 or m > 12:
        abort(400)
    return y, m


def money(x) -> str:
    return Money(int(x or 0)).format()


def cash_money(x) -> str:
    return f"{float(x or 0):,.2f}"


@bp.get("/")
def home():
    role()
    if role() == "manager":
        return redirect(url_for(".manager"))
    year, month = period()
    with open_sqlite(DB, timeout_seconds=20) as c:
        employee = current(c)
        if not employee:
            return redirect(url_for("allowances.select"))
        movements = c.execute(
            """SELECT e.id,e.entry_date,e.voucher,e.description,e.category,e.payee,
                      e.cash_in,e.cash_out,e.note FROM cash_entries e
               JOIN cash_months m ON m.id=e.month_id
               WHERE m.year=? AND m.month=? ORDER BY e.entry_date,e.id""",
            (year, month),
        ).fetchall()
        monthly = c.execute(
            """SELECT s.*,a.id advance_id FROM staff_spending s
               JOIN staff_advances a ON a.id=s.advance_id
               WHERE a.employee_id=? AND substr(s.spend_date,1,7)=?
               ORDER BY s.spend_date DESC,s.id DESC""",
            (employee["id"], f"{year:04d}-{month:02d}"),
        ).fetchall()
        advances = c.execute("SELECT id,amount_cents FROM staff_advances WHERE employee_id=?", (employee["id"],)).fetchall()
        totals = c.execute(
            """SELECT COALESCE(SUM(e.cash_in),0) i,COALESCE(SUM(e.cash_out),0) o FROM cash_entries e
               JOIN cash_months m ON m.id=e.month_id WHERE m.year=? AND m.month=?""",
            (year, month),
        ).fetchone()
        cash_month = c.execute("SELECT opening FROM cash_months WHERE year=? AND month=?", (year, month)).fetchone()
        available = sum(summary(c, a["id"])[0] for a in advances)
    return page(
        "الخزينة والمصروفات – عرض فقط",
        '''
    <div class="card"><strong>الموظف المختار: {{employee.name}}</strong> <a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف</a><p class="muted">يمكنك الاطلاع على الخزينة الرئيسية، لكن لا يمكنك تعديل حركاتها. طلبات المراجعة والعهدة تُرسل للمدير ولا تغير الأرصدة تلقائيًا.</p>
    <form method="get" class="fields"><div><label>السنة</label><input type="number" name="year" value="{{year}}" min="2000" max="2100"></div><div><label>الشهر</label><select name="month">{% for m in range(1,13) %}<option value="{{m}}" {% if m==month %}selected{% endif %}>{{m}}</option>{% endfor %}</select></div><div><button class="btn">عرض</button></div></form></div>
    <div class="card"><h2>ملخص الخزينة الرئيسية – {{month}}/{{year}}</h2><div class="grid"><div class="stat"><span>الوارد</span><b>{{cash_money(totals.i)}}</b></div><div class="stat"><span>المنصرف</span><b>{{cash_money(totals.o)}}</b></div><div class="stat"><span>رصيد نهاية الشهر بحسب الحركات</span><b>{{cash_money((opening or 0)+totals.i-totals.o)}}</b></div></div><div class="tablewrap"><table><tr><th>التاريخ</th><th>الإذن</th><th>البيان</th><th>التصنيف</th><th>المستلم</th><th>وارد</th><th>منصرف</th><th>ملاحظات</th><th>طلب مراجعة الحركة</th></tr>{% for e in movements %}<tr><td>{{e.entry_date}}</td><td>{{e.voucher}}</td><td>{{e.description}}</td><td>{{e.category}}</td><td>{{e.payee}}</td><td>{{cash_money(e.cash_in)}}</td><td>{{cash_money(e.cash_out)}}</td><td>{{e.note}}</td><td><form method="post" action="{{url_for('staff_requests.request_review')}}"><input type="hidden" name="csrf" value="{{token}}"><input type="hidden" name="cash_entry_id" value="{{e.id}}"><input name="note" required maxlength="1500" placeholder="سبب مراجعة الحركة رقم {{e.id}}" aria-label="سبب المراجعة للحركة {{e.id}}"><button class="btn secondary" type="submit">طلب مراجعة</button></form></td></tr>{% else %}<tr><td colspan="9">لا توجد حركات للشهر المحدد.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><h2>مصروفات الموظف من العهد – {{month}}/{{year}}</h2><p>إجمالي المصروفات: {{money(expense_total)}} جنيه | المتبقي في العهد الحالية: {{money(available)}} جنيه</p><div class="tablewrap"><table><tr><th>التاريخ</th><th>العهدة</th><th>المورد</th><th>البيان</th><th>المبلغ</th><th>الحالة</th><th>طلب مراجعة</th></tr>{% for s in monthly %}<tr><td>{{s.spend_date}}</td><td>{{s.advance_id}}</td><td>{{s.payee}}</td><td>{{s.description}}</td><td>{{money(s.amount_cents)}}</td><td>{{'معتمد' if s.status=='approved' else ('مرفوض' if s.status=='rejected' else 'معلق')}}</td><td><form action="{{url_for('staff_requests.request_review')}}" method="post"><input type="hidden" name="csrf" value="{{token}}"><input type="hidden" name="spending_id" value="{{s.id}}"><input name="note" required maxlength="1500" placeholder="سبب طلب المراجعة"><button class="btn secondary">إرسال للمراجعة</button></form></td></tr>{% else %}<tr><td colspan="7">لا توجد مصروفات للموظف في الشهر المحدد.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><a class="btn" href="{{url_for('staff_requests.my_requests')}}">طلب عهدة وطلباتي</a></div>
    ''',
        employee=employee,
        year=year,
        month=month,
        monthly=monthly,
        movements=movements,
        totals=totals,
        opening=cash_month["opening"] if cash_month else 0,
        token=csrf(),
        money=money,
        cash_money=cash_money,
        expense_total=sum(x["amount_cents"] for x in monthly if x["status"] != "rejected"),
        available=available,
    )


@bp.get("/requests")
def my_requests():
    if role() == "manager":
        return redirect(url_for(".manager"))
    with open_sqlite(DB, timeout_seconds=20) as c:
        employee = current(c)
        if not employee:
            return redirect(url_for("allowances.select"))
        balance = employee_balance(c, employee["id"])
        requests_list = c.execute(
            "SELECT * FROM staff_cash_requests WHERE employee_id=? ORDER BY id DESC LIMIT 50", (employee["id"],)
        ).fetchall()
    return page(
        "طلب عهدة وطلباتي",
        '''<div class="card"><strong>الموظف المختار: {{employee.name}}</strong> <a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف</a><p>إجمالي المتبقي مع الموظف من كل العهد: <strong>{{money(balance.remaining)}}</strong> جنيه</p></div>
    <div class="card"><h2>طلب عهدة جديدة</h2><form method="post" action="{{url_for('staff_requests.request_advance')}}" class="fields"><input type="hidden" name="csrf" value="{{token}}"><div><label>المبلغ المطلوب بالجنيه</label><input type="number" min="0.01" step="0.01" name="amount" required></div><div><label>الغرض من العهدة</label><textarea name="purpose" maxlength="1500" required></textarea></div><div><button class="btn">إرسال طلب العهدة للمدير</button></div></form></div>
    <div class="card"><h2>طلباتي السابقة</h2><div class="tablewrap"><table><tr><th>رقم</th><th>النوع</th><th>التاريخ</th><th>الطلب / الملاحظة</th><th>المبلغ</th><th>الحالة</th><th>رد المدير</th></tr>{% for r in requests %}<tr><td>{{r.id}}</td><td>{{'عهدة' if r.kind=='advance' else ('مراجعة حركة خزينة' if r.cash_entry_id else 'مراجعة مصروف عهدة')}}</td><td>{{r.created_at}}</td><td>{{r.purpose or r.note}}{% if r.cash_entry_id %} (حركة خزينة رقم {{r.cash_entry_id}}){% elif r.spending_id %} (مصروف عهدة رقم {{r.spending_id}}){% endif %}</td><td>{{money(r.amount_cents) if r.kind=='advance' else '—'}}</td><td>{{'معتمد' if r.status=='approved' else ('مرفوض' if r.status=='rejected' else 'بانتظار المدير')}}</td><td>{{r.manager_note}}</td></tr>{% else %}<tr><td colspan="7">لا توجد طلبات.</td></tr>{% endfor %}</table></div></div>''',
        employee=employee,
        balance=balance,
        requests=requests_list,
        money=money,
        token=csrf(),
    )


@bp.post("/request-advance")
def request_advance():
    check_post()
    with open_sqlite(DB, timeout_seconds=20) as c:
        employee = current(c)
    if not employee:
        abort(403)
    try:
        _container().submit_advance_request.execute(
            int(employee["id"]), request.form.get("amount"), request.form.get("purpose")
        )
    except DomainError as exc:
        abort(domain_error_status(exc))
    flash("تم إرسال طلب العهدة للمدير دون تغيير رصيد الخزينة.")
    return redirect(url_for(".my_requests"))


@bp.post("/request-review")
def request_review():
    check_post()
    with open_sqlite(DB, timeout_seconds=20) as c:
        employee = current(c)
    if not employee:
        abort(403)
    try:
        _container().submit_review_request.execute(
            employee_id=int(employee["id"]),
            raw_cash_id=request.form.get("cash_entry_id"),
            raw_spending_id=request.form.get("spending_id"),
            note=request.form.get("note"),
        )
    except DomainError as exc:
        abort(domain_error_status(exc))
    flash("تم إرسال طلب مراجعة الحركة إلى المدير دون تعديل البيانات أو الأرصدة.")
    return redirect(url_for(".home"))


@bp.get("/manager")
def manager():
    if role() != "manager":
        abort(403)
    with open_sqlite(DB, timeout_seconds=20) as c:
        items = c.execute(
            """SELECT r.*,e.name employee_name,
                      ce.entry_date cash_date,ce.voucher cash_voucher,ce.description cash_description,
                      ce.cash_in cash_in,ce.cash_out cash_out,ce.category cash_category,ce.payee cash_payee,
                      ce.note cash_note,s.spend_date spending_date,s.payee spending_payee,
                      s.category spending_category,s.description spending_description_full,
                      s.invoice spending_invoice,s.amount_cents spending_amount,s.status spending_status
               FROM staff_cash_requests r JOIN employees e ON e.id=r.employee_id
               LEFT JOIN staff_spending s ON s.id=COALESCE(r.spending_id,CASE WHEN r.target_type='spending' THEN r.target_id END)
               LEFT JOIN cash_entries ce ON ce.id=COALESCE(r.cash_entry_id,CASE WHEN r.target_type='cash' THEN r.target_id END)
               ORDER BY (r.status='pending') DESC,r.id DESC LIMIT 300"""
        ).fetchall()
        pending_spending = c.execute(
            """SELECT s.*,a.id advance_no,e.name employee_name FROM staff_spending s
               JOIN staff_advances a ON a.id=s.advance_id JOIN employees e ON e.id=a.employee_id
               WHERE s.status='pending' ORDER BY s.spend_date,s.id"""
        ).fetchall()
    pending_advances = [x for x in items if x["status"] == "pending" and x["kind"] == "advance"]
    pending_reviews = [x for x in items if x["status"] == "pending" and x["kind"] == "review"]
    return page(
        "طلبات العهد والمراجعة للمدير",
        '''
    <div class="grid" style="margin-bottom:16px"><div class="stat"><span>طلبات عهدة جديدة</span><b>{{pending_advances|length}}</b></div><div class="stat"><span>مصروفات عهد بانتظار الاعتماد</span><b>{{pending_spending|length}}</b></div><div class="stat"><span>طلبات مراجعة بانتظار القرار</span><b>{{pending_reviews|length}}</b></div></div>
    <div class="card"><h2>مصروفات عهد بانتظار الاعتماد</h2><p class="muted">اعتماد المصروف لا يخصم من الخزينة الرئيسية مرة أخرى، لأن العهدة خُصمت عند تسليمها.</p><div class="tablewrap"><table><tr><th>التاريخ</th><th>الموظف</th><th>العهدة</th><th>المستلم / المورد</th><th>البند</th><th>البيان</th><th>رقم الفاتورة</th><th>المبلغ</th><th>قرار المدير</th></tr>{% for s in pending_spending %}<tr><td>{{s.spend_date}}</td><td>{{s.employee_name}}</td><td><a href="{{url_for('allowances.detail',advance_id=s.advance_no)}}">#{{s.advance_no}}</a></td><td>{{s.payee}}</td><td>{{s.category}}</td><td>{{s.description}}</td><td>{{s.invoice or '—'}}</td><td>{{money(s.amount_cents)}}</td><td>{% if 'allowances_edit' in user_perms %}<form method="post" action="{{url_for('allowances.review',spend_id=s.id)}}"><input type="hidden" name="csrf_token" value="{{allow_token}}"><input type="hidden" name="return_to" value="requests"><button class="btn" name="decision" value="approved">اعتماد</button> <button class="btn secondary" name="decision" value="rejected">رفض</button></form>{% else %}عرض فقط{% endif %}</td></tr>{% else %}<tr><td colspan="9">لا توجد مصروفات عهد بانتظار الاعتماد.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><h2>طلبات العهدة والمراجعة</h2><div class="tablewrap"><table><tr><th>رقم</th><th>الموظف</th><th>النوع</th><th>الحركة الأصلية</th><th>سبب المراجعة</th><th>الحالة</th><th>قرار المدير / التعديل</th></tr>
    {% for x in items %}<tr><td>{{x.id}}</td><td>{{x.employee_name}}</td><td>{{'طلب عهدة' if x.kind=='advance' else ('مراجعة حركة خزينة' if x.target_type=='cash' or x.cash_entry_id else 'مراجعة مصروف عهدة')}}</td>
    <td>{% if x.kind=='advance' %}{{money(x.amount_cents)}} جنيه — {{x.purpose}}{% elif x.target_type=='cash' or x.cash_entry_id %}حركة رقم {{x.target_id or x.cash_entry_id}} — {{x.cash_date or 'تم إلغاؤها'}} — {{x.cash_description or 'راجع سجل الطلب'}} (وارد {{cash_money(x.cash_in)}} / منصرف {{cash_money(x.cash_out)}}){% else %}مصروف عهدة رقم {{x.target_id or x.spending_id}} — {{x.spending_date or '—'}} — {{x.spending_description_full or 'راجع سجل الطلب'}} — {{money(x.spending_amount or 0)}}، الحالة: {{x.spending_status or 'غير موجود'}}{% endif %}</td>
    <td>{{x.note or x.purpose}}</td><td>{{'معلق' if x.status=='pending' else ('معتمد كما هو' if x.decision_action=='approve' else ('تم التعديل والاعتماد' if x.decision_action=='change' else ('تم إلغاء العملية' if x.decision_action=='cancel' else ('معتمد' if x.status=='approved' else 'مرفوض'))))}}</td>
    <td>{% if x.kind=='review' and x.status=='pending' and 'requests_edit' in user_perms %}
      <form method="post" action="{{url_for('staff_requests.review_action',request_id=x.id)}}" style="display:flex;gap:6px;flex-wrap:wrap;align-items:center"><input type="hidden" name="csrf" value="{{token}}"><input name="manager_note" maxlength="1500" placeholder="ملاحظة المدير"><button class="btn" name="action" value="approve">اعتماد كما هو</button><button class="btn secondary" name="action" value="cancel" onclick="return confirm('تأكيد إلغاء العملية الأصلية؟ سيتم تحديث الأرصدة والتسويات وتسجيل العملية في السجل.')">إلغاء العملية</button></form>
      <details style="margin-top:8px"><summary class="btn secondary">تعديل العملية</summary><form method="post" action="{{url_for('staff_requests.review_action',request_id=x.id)}}" class="fields" style="margin-top:8px"><input type="hidden" name="csrf" value="{{token}}"><input type="hidden" name="action" value="change">
      {% if x.target_type=='cash' or x.cash_entry_id %}<div><label>التاريخ</label><input type="date" name="entry_date" value="{{x.cash_date or ''}}" required></div><div><label>رقم الإذن</label><input name="voucher" value="{{x.cash_voucher or ''}}"></div><div><label>البيان</label><input name="description" value="{{x.cash_description or ''}}" required></div><div><label>البند</label><input name="category" value="{{x.cash_category or ''}}"></div><div><label>المستلم</label><input name="payee" value="{{x.cash_payee or ''}}"></div><div><label>وارد</label><input type="number" min="0" step="0.01" name="cash_in" value="{{'%.2f'|format(x.cash_in or 0)}}"></div><div><label>منصرف</label><input type="number" min="0" step="0.01" name="cash_out" value="{{'%.2f'|format(x.cash_out or 0)}}"></div><div style="grid-column:1/-1"><label>ملاحظات</label><textarea name="note">{{x.cash_note or ''}}</textarea></div>
      {% else %}<div><label>التاريخ</label><input type="date" name="spend_date" value="{{x.spending_date or ''}}" required></div><div><label>المستفيد / المورد</label><input name="payee" value="{{x.spending_payee or ''}}" required></div><div><label>البند</label><input name="category" value="{{x.spending_category or ''}}" required></div><div><label>البيان</label><input name="description" value="{{x.spending_description_full or ''}}" required></div><div><label>رقم الفاتورة</label><input name="invoice" value="{{x.spending_invoice or ''}}"></div><div><label>المبلغ بالجنيه</label><input type="number" min="0.01" step="0.01" name="amount" value="{{'%.2f'|format((x.spending_amount or 0)/100)}}" required></div>{% endif %}
      <div style="grid-column:1/-1"><label>سبب / ملاحظة التعديل</label><textarea name="manager_note" maxlength="1500" required></textarea></div><div><button class="btn" type="submit">حفظ التعديل واعتماده</button></div></form></details>
    {% elif x.kind=='advance' and x.status=='pending' and 'requests_edit' in user_perms %}<form method="post" action="{{url_for('staff_requests.decide',request_id=x.id)}}"><input type="hidden" name="csrf" value="{{token}}"><input name="manager_note" maxlength="1500" placeholder="ملاحظة المدير"><button class="btn" name="decision" value="approved">موافقة</button> <button class="btn secondary" name="decision" value="rejected">رفض</button></form>{% else %}{{x.manager_note or ('بانتظار قرار المدير' if x.status=='pending' else '')}}{% endif %}</td></tr>{% else %}<tr><td colspan="7">لا توجد طلبات حتى الآن.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><a class="btn secondary" href="{{url_for('staff_requests.review_log')}}">سجل قرارات وتعديلات المراجعة</a></div>''',
        items=items,
        pending_spending=pending_spending,
        pending_advances=pending_advances,
        pending_reviews=pending_reviews,
        money=money,
        cash_money=cash_money,
        token=csrf(),
        allow_token=get_csrf_token("csrf_token"),
    )


@bp.post("/manager/<int:request_id>/decide")
def decide(request_id: int):
    """Approve or reject a pending advance request (restores missing route referenced in template & sections.py)."""
    if role() != "manager":
        abort(403)
    check_post()
    try:
        _container().decide_advance_request.execute(
            current_actor(),
            request_id,
            request.form.get("decision", ""),
            request.form.get("manager_note", ""),
        )
    except DomainError as exc:
        abort(domain_error_status(exc))
    flash("تم تحديث قرار طلب العهدة.")
    return redirect(url_for(".manager"))


@bp.get("/manager/review-log")
def review_log():
    if role() != "manager":
        abort(403)
    with open_sqlite(DB, timeout_seconds=20) as c:
        rows = c.execute(
            """SELECT l.*,e.name employee_name FROM staff_cash_review_log l
               LEFT JOIN staff_cash_requests r ON r.id=l.request_id
               LEFT JOIN employees e ON e.id=r.employee_id
               ORDER BY l.id DESC LIMIT 500"""
        ).fetchall()
    return page(
        "سجل مراجعة طلبات الموظفين",
        '''<div class="card"><h2>سجل قرارات المدير والتغييرات</h2><div class="tablewrap"><table><tr><th>التاريخ</th><th>الطلب</th><th>الموظف</th><th>النوع</th><th>الحركة</th><th>القرار</th><th>قبل التعديل</th><th>بعد التعديل</th><th>ملاحظة المدير</th></tr>{% for x in rows %}<tr><td>{{x.created_at}}</td><td>#{{x.request_id}}</td><td>{{x.employee_name or '—'}}</td><td>{{x.target_type}}</td><td>#{{x.target_id}}</td><td>{{x.action}}</td><td><pre style="white-space:pre-wrap;max-width:320px">{{x.before_json}}</pre></td><td><pre style="white-space:pre-wrap;max-width:320px">{{x.after_json}}</pre></td><td>{{x.note}}</td></tr>{% else %}<tr><td colspan="9">لا توجد سجلات.</td></tr>{% endfor %}</table></div></div>''',
        rows=rows,
    )


@bp.post("/manager/<int:request_id>/review-action")
def review_action(request_id: int):
    if role() != "manager":
        abort(403)
    check_post()
    try:
        done_action = _container().handle_review_action.execute(
            current_actor(),
            request_id=request_id,
            action=request.form.get("action", ""),
            manager_note=request.form.get("manager_note", ""),
            form_data=request.form,
        )
    except DomainError as exc:
        status = domain_error_status(exc)
        if status in (403, 404, 409):
            abort(status)
        flash(exc.message)
        return redirect(url_for(".manager"))

    flash(
        {
            "approve": "تم اعتماد العملية كما هي.",
            "change": "تم تعديل العملية واعتمادها وتحديث الأرصدة والتسويات.",
            "cancel": "تم إلغاء العملية وتحديث الأرصدة والتسويات وسجل التدقيق.",
        }[done_action]
    )
    return redirect(url_for(".manager"))
