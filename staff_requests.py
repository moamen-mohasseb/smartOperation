"""Read-only staff cash views and manager-reviewed employee requests."""
import secrets, sqlite3, calendar
from datetime import date
from flask import Blueprint, request, session, redirect, url_for, abort, flash
from acl import manager_like
from allowances import cents, select_employee, summary, employee_balance
from cash_routes import get_month

bp=Blueprint('staff_requests',__name__,url_prefix='/staff-cash')
DB=None; page=None

def db():
    c=sqlite3.connect(DB,timeout=20,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA busy_timeout=20000')
    return c

def setup(database,render):
    global DB,page
    DB=database;page=render
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS staff_cash_requests(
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
        CREATE INDEX IF NOT EXISTS ix_staff_cash_requests_employee ON staff_cash_requests(employee_id,status);
        ''')
        # Non-destructive schema migration for existing SMART V5 databases.
        columns={r['name'] for r in c.execute('PRAGMA table_info(staff_cash_requests)')}
        if 'cash_entry_id' not in columns:
            c.execute('ALTER TABLE staff_cash_requests ADD COLUMN cash_entry_id INTEGER REFERENCES cash_entries(id)')
        c.execute('CREATE INDEX IF NOT EXISTS ix_staff_cash_requests_cash_entry ON staff_cash_requests(cash_entry_id)')

def pending_counts(c):
    requests=c.execute("SELECT COUNT(*) n FROM staff_cash_requests WHERE status='pending'").fetchone()['n']
    spending=c.execute("SELECT COUNT(*) n FROM staff_spending WHERE status='pending'").fetchone()['n']
    return requests,spending

@bp.app_context_processor
def inject_pending_count():
    def pending_staff_count():
        if not manager_like() or not DB:return 0
        try:
            with db() as c:return sum(pending_counts(c))
        except sqlite3.Error:return 0
    return {'pending_staff_count':pending_staff_count}

def role():
    value=session.get('role')
    if value=='mills_manager':value='manager'   # custom accounts act as manager inside sections they were granted
    if value not in ('staff','manager'):abort(403)
    return value

def csrf():
    if 'staff_cash_csrf' not in session:session['staff_cash_csrf']=secrets.token_urlsafe(24)
    return session['staff_cash_csrf']

def check_post():
    if not secrets.compare_digest(request.form.get('csrf',''),csrf()):abort(400)

def current(c):
    if role()!='staff':abort(403)
    employee=select_employee(c)
    if not employee:return None
    return employee

def period():
    now=date.today()
    try:y=int(request.values.get('year',now.year));m=int(request.values.get('month',now.month))
    except ValueError:abort(400)
    if y<2000 or y>2100 or m<1 or m>12:abort(400)
    return y,m

def money(x):return f'{float(x)/100:,.2f}'

def cash_money(x):return f'{float(x or 0):,.2f}'

@bp.get('/')
def home():
    role()
    if role()=='manager':return redirect(url_for('.manager'))
    year,month=period()
    with db() as c:
        employee=current(c)
        if not employee:return redirect(url_for('allowances.select'))
        # Main cash is visible to staff ONLY through this read-only view.
        movements=c.execute('''SELECT e.id,e.entry_date,e.voucher,e.description,e.category,e.payee,
            e.cash_in,e.cash_out,e.note FROM cash_entries e
            JOIN cash_months m ON m.id=e.month_id
            WHERE m.year=? AND m.month=? ORDER BY e.entry_date,e.id''',(year,month)).fetchall()
        monthly=c.execute('''SELECT s.*,a.id advance_id FROM staff_spending s
            JOIN staff_advances a ON a.id=s.advance_id
            WHERE a.employee_id=? AND substr(s.spend_date,1,7)=?
            ORDER BY s.spend_date DESC,s.id DESC''',(employee['id'],f'{year:04d}-{month:02d}')).fetchall()
        advances=c.execute('SELECT id,amount_cents FROM staff_advances WHERE employee_id=?',(employee['id'],)).fetchall()
        totals=c.execute('''SELECT COALESCE(SUM(e.cash_in),0) i,COALESCE(SUM(e.cash_out),0) o FROM cash_entries e
            JOIN cash_months m ON m.id=e.month_id WHERE m.year=? AND m.month=?''',(year,month)).fetchone()
        cash_month=c.execute('SELECT opening FROM cash_months WHERE year=? AND month=?',(year,month)).fetchone()
        available=sum(summary(c,a['id'])[0] for a in advances)
    return page('الخزينة والمصروفات – عرض فقط','''
    <div class="card"><strong>الموظف المختار: {{employee.name}}</strong> <a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف</a><p class="muted">يمكنك الاطلاع على الخزينة الرئيسية، لكن لا يمكنك تعديل حركاتها. طلبات المراجعة والعهدة تُرسل للمدير ولا تغير الأرصدة تلقائيًا.</p>
    <form method="get" class="fields"><div><label>السنة</label><input type="number" name="year" value="{{year}}" min="2000" max="2100"></div><div><label>الشهر</label><select name="month">{% for m in range(1,13) %}<option value="{{m}}" {% if m==month %}selected{% endif %}>{{m}}</option>{% endfor %}</select></div><div><button class="btn">عرض</button></div></form></div>
    <div class="card"><h2>ملخص الخزينة الرئيسية – {{month}}/{{year}}</h2><div class="grid"><div class="stat"><span>الوارد</span><b>{{cash_money(totals.i)}}</b></div><div class="stat"><span>المنصرف</span><b>{{cash_money(totals.o)}}</b></div><div class="stat"><span>رصيد نهاية الشهر بحسب الحركات</span><b>{{cash_money((opening or 0)+totals.i-totals.o)}}</b></div></div><div class="tablewrap"><table><tr><th>التاريخ</th><th>الإذن</th><th>البيان</th><th>التصنيف</th><th>المستلم</th><th>وارد</th><th>منصرف</th><th>ملاحظات</th><th>طلب مراجعة الحركة</th></tr>{% for e in movements %}<tr><td>{{e.entry_date}}</td><td>{{e.voucher}}</td><td>{{e.description}}</td><td>{{e.category}}</td><td>{{e.payee}}</td><td>{{cash_money(e.cash_in)}}</td><td>{{cash_money(e.cash_out)}}</td><td>{{e.note}}</td><td><form method="post" action="{{url_for('staff_requests.request_review')}}"><input type="hidden" name="csrf" value="{{token}}"><input type="hidden" name="cash_entry_id" value="{{e.id}}"><input name="note" required maxlength="1500" placeholder="سبب مراجعة الحركة رقم {{e.id}}" aria-label="سبب المراجعة للحركة {{e.id}}"><button class="btn secondary" type="submit">طلب مراجعة</button></form></td></tr>{% else %}<tr><td colspan="9">لا توجد حركات للشهر المحدد.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><h2>مصروفات الموظف من العهد – {{month}}/{{year}}</h2><p>إجمالي المصروفات: {{money(expense_total)}} جنيه | المتبقي في العهد الحالية: {{money(available)}} جنيه</p><div class="tablewrap"><table><tr><th>التاريخ</th><th>العهدة</th><th>المورد</th><th>البيان</th><th>المبلغ</th><th>الحالة</th><th>طلب مراجعة</th></tr>{% for s in monthly %}<tr><td>{{s.spend_date}}</td><td>{{s.advance_id}}</td><td>{{s.payee}}</td><td>{{s.description}}</td><td>{{money(s.amount_cents)}}</td><td>{{'معتمد' if s.status=='approved' else ('مرفوض' if s.status=='rejected' else 'معلق')}}</td><td><form action="{{url_for('staff_requests.request_review')}}" method="post"><input type="hidden" name="csrf" value="{{token}}"><input type="hidden" name="spending_id" value="{{s.id}}"><input name="note" required maxlength="1500" placeholder="سبب طلب المراجعة"><button class="btn secondary">إرسال للمراجعة</button></form></td></tr>{% else %}<tr><td colspan="7">لا توجد مصروفات للموظف في الشهر المحدد.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><a class="btn" href="{{url_for('staff_requests.my_requests')}}">طلب عهدة وطلباتي</a></div>
    ''',employee=employee,year=year,month=month,monthly=monthly,movements=movements,totals=totals,opening=cash_month['opening'] if cash_month else 0,token=csrf(),money=money,cash_money=cash_money,expense_total=sum(x['amount_cents'] for x in monthly if x['status']!='rejected'),available=available)

@bp.get('/requests')
def my_requests():
    if role()=='manager':return redirect(url_for('.manager'))
    with db() as c:
        employee=current(c)
        if not employee:return redirect(url_for('allowances.select'))
        balance=employee_balance(c,employee['id'])
        requests=c.execute('SELECT * FROM staff_cash_requests WHERE employee_id=? ORDER BY id DESC LIMIT 50',(employee['id'],)).fetchall()
    return page('طلب عهدة وطلباتي','''<div class="card"><strong>الموظف المختار: {{employee.name}}</strong> <a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف</a><p>إجمالي المتبقي مع الموظف من كل العهد: <strong>{{money(balance.remaining)}}</strong> جنيه</p></div>
    <div class="card"><h2>طلب عهدة جديدة</h2><form method="post" action="{{url_for('staff_requests.request_advance')}}" class="fields"><input type="hidden" name="csrf" value="{{token}}"><div><label>المبلغ المطلوب بالجنيه</label><input type="number" min="0.01" step="0.01" name="amount" required></div><div><label>الغرض من العهدة</label><textarea name="purpose" maxlength="1500" required></textarea></div><div><button class="btn">إرسال طلب العهدة للمدير</button></div></form></div>
    <div class="card"><h2>طلباتي السابقة</h2><div class="tablewrap"><table><tr><th>رقم</th><th>النوع</th><th>التاريخ</th><th>الطلب / الملاحظة</th><th>المبلغ</th><th>الحالة</th><th>رد المدير</th></tr>{% for r in requests %}<tr><td>{{r.id}}</td><td>{{'عهدة' if r.kind=='advance' else ('مراجعة حركة خزينة' if r.cash_entry_id else 'مراجعة مصروف عهدة')}}</td><td>{{r.created_at}}</td><td>{{r.purpose or r.note}}{% if r.cash_entry_id %} (حركة خزينة رقم {{r.cash_entry_id}}){% elif r.spending_id %} (مصروف عهدة رقم {{r.spending_id}}){% endif %}</td><td>{{money(r.amount_cents) if r.kind=='advance' else '—'}}</td><td>{{'معتمد' if r.status=='approved' else ('مرفوض' if r.status=='rejected' else 'بانتظار المدير')}}</td><td>{{r.manager_note}}</td></tr>{% else %}<tr><td colspan="7">لا توجد طلبات.</td></tr>{% endfor %}</table></div></div>''',employee=employee,balance=balance,requests=requests,money=money,token=csrf())

@bp.post('/request-advance')
def request_advance():
    check_post()
    try:amount=cents(request.form.get('amount'))
    except ValueError:abort(400)
    purpose=request.form.get('purpose','').strip()[:1500]
    if not purpose:abort(400)
    with db() as c:
        employee=current(c)
        if not employee:abort(403)
        c.execute('INSERT INTO staff_cash_requests(employee_id,kind,amount_cents,purpose) VALUES(?,?,?,?)',(employee['id'],'advance',amount,purpose))
    flash('تم إرسال طلب العهدة للمدير دون تغيير رصيد الخزينة.')
    return redirect(url_for('.my_requests'))

@bp.post('/request-review')
def request_review():
    check_post()
    note=request.form.get('note','').strip()[:1500]
    if not note:abort(400)
    has_cash=request.form.get('cash_entry_id','').strip()
    has_spending=request.form.get('spending_id','').strip()
    # A review must target exactly one existing movement, never an arbitrary ID.
    if bool(has_cash)==bool(has_spending):abort(400)
    try:
        target_id=int(has_cash or has_spending)
    except ValueError:abort(400)
    if target_id<=0:abort(400)
    with db() as c:
        employee=current(c)
        if not employee:abort(403)
        if has_cash:
            target=c.execute('SELECT id FROM cash_entries WHERE id=?',(target_id,)).fetchone()
        else:
            target=c.execute("""SELECT s.id FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id
                WHERE s.id=? AND a.employee_id=?""",(target_id,employee['id'])).fetchone()
        if not target:abort(404)
        c.execute("""INSERT INTO staff_cash_requests(employee_id,kind,spending_id,cash_entry_id,note)
            VALUES(?,?,?,?,?)""",(employee['id'],'review',target_id if has_spending else None,target_id if has_cash else None,note))
    flash('تم إرسال طلب مراجعة الحركة إلى المدير دون تعديل البيانات أو الأرصدة.')
    return redirect(url_for('.home'))

@bp.get('/manager')
def manager():
    if role()!='manager':abort(403)
    with db() as c:
        items=c.execute('''SELECT r.*,e.name employee_name,s.description spending_description,
                ce.entry_date cash_date,ce.voucher cash_voucher,ce.description cash_description,
                ce.cash_in cash_in,ce.cash_out cash_out
            FROM staff_cash_requests r JOIN employees e ON e.id=r.employee_id
            LEFT JOIN staff_spending s ON s.id=r.spending_id
            LEFT JOIN cash_entries ce ON ce.id=r.cash_entry_id
            ORDER BY (r.status='pending') DESC,r.id DESC LIMIT 300''').fetchall()
        pending_spending=c.execute('''SELECT s.*,a.id advance_no,e.name employee_name FROM staff_spending s
            JOIN staff_advances a ON a.id=s.advance_id JOIN employees e ON e.id=a.employee_id
            WHERE s.status='pending' ORDER BY s.spend_date,s.id''').fetchall()
    pending_advances=[x for x in items if x['status']=='pending' and x['kind']=='advance']
    pending_reviews=[x for x in items if x['status']=='pending' and x['kind']=='review']
    return page('طلبات العهد والمراجعة للمدير','''<div class="grid" style="margin-bottom:16px"><div class="stat"><span>طلبات عهدة جديدة بانتظار قرارك</span><b>{{pending_advances|length}}</b></div><div class="stat"><span>مصروفات عهد بانتظار الاعتماد</span><b>{{pending_spending|length}}</b></div><div class="stat"><span>طلبات مراجعة بانتظار الرد</span><b>{{pending_reviews|length}}</b></div></div>
    <div class="card"><h2>مصروفات عهد بانتظار الاعتماد</h2><p class="muted">اعتماد المصروف لا يخصم من الخزينة الرئيسية مرة أخرى، لأن العهدة خُصمت عند تسليمها.</p><div class="tablewrap"><table><tr><th>التاريخ</th><th>الموظف</th><th>العهدة</th><th>المستلم / المورد</th><th>البند</th><th>البيان</th><th>رقم الفاتورة</th><th>المبلغ</th><th>قرار المدير</th></tr>{% for s in pending_spending %}<tr><td>{{s.spend_date}}</td><td>{{s.employee_name}}</td><td><a href="{{url_for('allowances.detail',advance_id=s.advance_no)}}">#{{s.advance_no}}</a></td><td>{{s.payee}}</td><td>{{s.category}}</td><td>{{s.description}}</td><td>{{s.invoice or '—'}}</td><td>{{money(s.amount_cents)}}</td><td><form method="post" action="{{url_for('allowances.review',spend_id=s.id)}}"><input type="hidden" name="return_to" value="requests"><button class="btn" name="decision" value="approved">اعتماد</button> <button class="btn secondary" name="decision" value="rejected">رفض</button></form></td></tr>{% else %}<tr><td colspan="9">لا توجد مصروفات عهد بانتظار الاعتماد.</td></tr>{% endfor %}</table></div></div>
    <div class="card"><h2>طلبات العهدة والمراجعة</h2><p>الاعتماد المالي لطلب العهدة ينشئ عملية خصم واحدة من الخزينة الرئيسية. اعتماد طلب مراجعة المصروف يثبت الاستجابة للمراجعة فقط، ولا يغير المصروف المسجل.</p><div class="tablewrap"><table><tr><th>رقم</th><th>الموظف</th><th>النوع</th><th>التفاصيل</th><th>الحالة</th><th>قرار المدير</th></tr>{% for x in items %}<tr><td>{{x.id}}</td><td>{{x.employee_name}}</td><td>{{'طلب عهدة' if x.kind=='advance' else ('مراجعة حركة خزينة' if x.cash_entry_id else 'مراجعة مصروف عهدة')}}</td><td>{% if x.kind=='advance' %}{{money(x.amount_cents)}} جنيه — {{x.purpose}}{% else %}{% if x.cash_entry_id %}حركة رقم {{x.cash_entry_id}} بتاريخ {{x.cash_date}}، إذن {{x.cash_voucher}} — {{x.cash_description}} (وارد: {{cash_money(x.cash_in)}} / منصرف: {{cash_money(x.cash_out)}} جنيه){% else %}مصروف عهدة رقم {{x.spending_id}} — {{x.spending_description}}{% endif %} — <strong>سبب المراجعة:</strong> {{x.note}}{% endif %}</td><td>{{'معلق' if x.status=='pending' else ('معتمد' if x.status=='approved' else 'مرفوض')}}</td><td>{% if x.status=='pending' %}<form method="post" action="{{url_for('staff_requests.decide',request_id=x.id)}}"><input type="hidden" name="csrf" value="{{token}}"><input name="manager_note" maxlength="1500" placeholder="ملاحظة المدير"><button class="btn" name="decision" value="approved">موافقة</button> <button class="btn secondary" name="decision" value="rejected">رفض</button></form>{% else %}{{x.manager_note}}{% endif %}</td></tr>{% else %}<tr><td colspan="6">لا توجد طلبات حتى الآن.</td></tr>{% endfor %}</table></div></div>''',items=items,pending_spending=pending_spending,pending_advances=pending_advances,pending_reviews=pending_reviews,money=money,cash_money=cash_money,token=csrf())

@bp.post('/manager/<int:request_id>/decide')
def decide(request_id):
    if role()!='manager':abort(403)
    check_post()
    decision=request.form.get('decision')
    if decision not in ('approved','rejected'):abort(400)
    manager_note=request.form.get('manager_note','').strip()[:1500]
    with db() as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            r=c.execute('SELECT * FROM staff_cash_requests WHERE id=?',(request_id,)).fetchone()
            if not r:abort(404)
            if r['status']!='pending':abort(409)
            advance_id=None
            if r['kind']=='advance' and decision=='approved':
                employee=c.execute('SELECT name FROM employees WHERE id=? AND active=1',(r['employee_id'],)).fetchone()
                if not employee:abort(400)
                today=date.today()
                m=get_month(c,today.year,today.month,True)
                amt=r['amount_cents']/100
                cursor=c.execute('''INSERT INTO cash_entries(month_id,entry_date,description,category,cash_in,cash_out,payee,voucher,note)
                    VALUES(?,?,?,'عهدة',0,?,?,?,?)''',(m['id'],today.isoformat(),'عهدة معتمدة للموظف '+employee['name'],amt,employee['name'],f'REQ-{request_id}',r['purpose']))
                advance_id=c.execute('''INSERT INTO staff_advances(employee_id,amount_cents,paid_date,cash_entry_id,voucher,note)
                    VALUES(?,?,?,?,?,?)''',(r['employee_id'],r['amount_cents'],today.isoformat(),cursor.lastrowid,f'REQ-{request_id}',r['purpose'])).lastrowid
            c.execute('''UPDATE staff_cash_requests SET status=?,decided_at=CURRENT_TIMESTAMP,decided_by=?,manager_note=?,advance_id=? WHERE id=? AND status='pending' ''',(decision,session.get('account'),manager_note,advance_id,request_id))
            c.commit()
        except BaseException:c.rollback();raise
    flash('تم تسجيل القرار بنجاح.' if decision=='approved' else 'تم رفض الطلب.')
    return redirect(url_for('.manager'))
