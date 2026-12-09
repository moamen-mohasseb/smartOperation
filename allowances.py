"""Employee advances: one transfer from main cash per allocation, itemized spending stays in the employee subledger."""
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import date
from flask import Blueprint, request, session, redirect, url_for, flash, abort, render_template_string, Response
from acl import manager_like
from cash_routes import get_month

bp=Blueprint('allowances',__name__,url_prefix='/advances')
DB=None; page=None

def money(v): return f'{v/100:,.2f}'
def cents(value):
    try:
        d=Decimal(str(value).replace(',','').strip())
        if not d.is_finite() or d<=0 or d>Decimal('100000000'):raise ValueError()
        return int((d*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError,TypeError):raise ValueError('المبلغ يجب أن يكون رقمًا موجبًا')

def db():
    c=sqlite3.connect(DB,timeout=15,isolation_level=None)
    c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=15000');return c

def setup(database,render):
    global DB,page;DB=database;page=render
    with db() as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS staff_advances(
            id INTEGER PRIMARY KEY,employee_id INTEGER NOT NULL REFERENCES employees(id),
            amount_cents INTEGER NOT NULL CHECK(amount_cents>0),paid_date TEXT NOT NULL,
            cash_entry_id INTEGER REFERENCES cash_entries(id),voucher TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS staff_spending(
            id INTEGER PRIMARY KEY, advance_id INTEGER NOT NULL REFERENCES staff_advances(id),
            spend_date TEXT NOT NULL,payee TEXT NOT NULL,category TEXT NOT NULL,
            description TEXT NOT NULL,invoice TEXT NOT NULL DEFAULT '',
            amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
            note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TEXT,review_note TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS advance_returns(
            id INTEGER PRIMARY KEY,advance_id INTEGER NOT NULL REFERENCES staff_advances(id),
            amount_cents INTEGER NOT NULL CHECK(amount_cents>0),return_date TEXT NOT NULL,
            cash_entry_id INTEGER REFERENCES cash_entries(id),note TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS ix_advances_employee ON staff_advances(employee_id);
        CREATE INDEX IF NOT EXISTS ix_spending_advance ON staff_spending(advance_id);
        ''')

def summary(c,adv):
    spent=c.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM staff_spending WHERE advance_id=? AND status!='rejected'",(adv,)).fetchone()['s']
    returns=c.execute('SELECT COALESCE(SUM(amount_cents),0) s FROM advance_returns WHERE advance_id=?',(adv,)).fetchone()['s']
    amount=c.execute('SELECT amount_cents FROM staff_advances WHERE id=?',(adv,)).fetchone()
    return (amount['amount_cents']-spent-returns,spent,returns) if amount else (0,0,0)

def employee_balance(c,employee_id):
    """All of one employee's advances, oldest first, plus combined totals."""
    rows=c.execute('SELECT id FROM staff_advances WHERE employee_id=? ORDER BY paid_date,id',(employee_id,)).fetchall()
    balance={'received':0,'spent':0,'returns':0,'remaining':0,'advances':[]}
    for row in rows:
        remaining,spent,returned=summary(c,row['id'])
        balance['received']+=remaining+spent+returned;balance['spent']+=spent;balance['returns']+=returned;balance['remaining']+=remaining
        balance['advances'].append({'id':row['id'],'remaining':remaining})
    return balance

def require_manager():
    if not manager_like():abort(403)

def select_employee(c):
    if manager_like():return None
    selected=session.get('staff_employee')
    if not selected:
        default=c.execute("SELECT id FROM employees WHERE TRIM(name)=? AND active=1 LIMIT 1",('صباح مسعود',)).fetchone()
        if default:
            selected=default['id'];session['staff_employee']=selected
        else:return None
    return c.execute('SELECT id,name FROM employees WHERE id=? AND active=1',(selected,)).fetchone()

@bp.route('/select',methods=['GET','POST'])
def select():
    with db() as c:
        employees=c.execute('SELECT id,name FROM employees WHERE active=1 ORDER BY name').fetchall()
        if not session.get('staff_employee'):
            default=next((e for e in employees if e['name'].strip()=='صباح مسعود'),None)
            if default:session['staff_employee']=default['id']
        if request.method=='POST':
            eid=request.form.get('employee_id','')
            if not eid.isdigit() or not any(str(e['id'])==eid for e in employees):abort(400)
            session['staff_employee']=int(eid)
            return redirect(url_for('.home'))
    return page('اختيار اسم الموظف – حساب العهد','''<div class="card"><p>هذا الحساب مشترك، واختيار الاسم لا يثبت هوية المستخدم. تظهر عهدة الاسم المختار فقط.</p><form method="post" class="fields"><div><label>الموظف</label><select name="employee_id" required>{% for e in employees %}<option value="{{e.id}}" {% if e.id==selected %}selected{% endif %}>{{e.name}}</option>{% endfor %}</select></div><div><button class="btn">فتح عهدتي</button></div></form></div>''',employees=employees,selected=session.get('staff_employee'))

STAFF_HOME=r'''<div class="card"><strong>الموظف المختار: {{employee.name}}</strong> <a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف</a></div>
    <div class="grid" style="margin-bottom:16px"><div class="stat"><span>إجمالي المستلم</span><b>{{money(balance.received)}}</b></div><div class="stat"><span>إجمالي المصروفات (معتمدة ومعلقة)</span><b>{{money(balance.spent)}}</b></div><div class="stat"><span>إجمالي المرتجع</span><b>{{money(balance.returns)}}</b></div><div class="stat"><span>إجمالي المتبقي مع الموظف</span><b>{{money(balance.remaining)}}</b></div></div>
    <div class="card"><div class="actions"><a class="btn" href="{{url_for('allowances.add_expense')}}">إضافة مصروف</a><a class="btn secondary" href="{{url_for('staff_requests.my_requests')}}">طلب عهدة وطلباتي</a></div></div>
    <div class="card"><h2>سجل العهد</h2><div class="tablewrap"><table><thead><tr><th>تاريخ الاستلام</th><th>المستلم</th><th>المصروف</th><th>المرتجع</th><th>المتبقي</th><th>تفاصيل</th></tr></thead><tbody>{% for a in items %}<tr><td>{{a.paid_date}}</td><td>{{money(a.amount_cents)}}</td><td>{{money(a.spent)}}</td><td>{{money(a.returns)}}</td><td>{{money(a.remaining)}}</td><td><a href="{{url_for('allowances.detail',advance_id=a.id)}}">فتح العهدة</a></td></tr>{% else %}<tr><td colspan="6">لا توجد عهد مسجلة.</td></tr>{% endfor %}</tbody></table></div></div>'''

EXPENSE_PAGE=r'''<div class="card"><strong>الموظف المختار: {{employee.name}}</strong> <a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف</a></div>
    <div class="grid" style="margin-bottom:16px"><div class="stat"><span>إجمالي المستلم</span><b>{{money(balance.received)}}</b></div><div class="stat"><span>إجمالي المصروفات (معتمدة ومعلقة)</span><b>{{money(balance.spent)}}</b></div><div class="stat"><span>إجمالي المرتجع</span><b>{{money(balance.returns)}}</b></div><div class="stat"><span>إجمالي المتاح للصرف</span><b>{{money(balance.remaining)}}</b></div></div>
    {% if balance.remaining>0 %}<div class="card"><h2>إضافة مصروف</h2><p class="muted">اكتب المصروف مرة واحدة، وسيخصمه البرنامج من إجمالي المتاح بدءًا من أقدم عهدة. يبقى المصروف معلقًا حتى يعتمده المدير.</p><form method="post" class="fields"><div><label>التاريخ</label><input type="date" name="spend_date" value="{{today}}" required></div><div><label>المبلغ</label><input type="number" name="amount" step="0.01" min="0.01" max="{{'%.2f'|format(balance.remaining/100)}}" required></div><div><label>المستلم أو المورد</label><input name="payee" required></div><div><label>التصنيف</label><input name="category" list="staff-categories" required><datalist id="staff-categories"><option>مستلزمات مكتبية</option><option>كهرباء</option><option>صيانة</option><option>انتقالات</option><option>ضيافة</option><option>مشتريات</option></datalist></div><div><label>تفاصيل ما تم شراؤه / سبب الصرف</label><input name="description" required></div><div><label>رقم الفاتورة</label><input name="invoice"></div><div><label>ملاحظات</label><input name="note"></div><div><button class="btn">حفظ المصروف</button></div></form></div>{% else %}<div class="card"><p>لا يوجد رصيد متاح للصرف.</p><a class="btn" href="{{url_for('staff_requests.my_requests')}}">طلب عهدة جديدة</a></div>{% endif %}
    <div class="card"><h2>آخر المصروفات</h2><div class="tablewrap"><table><tr><th>التاريخ</th><th>المستلم / المورد</th><th>البيان</th><th>التصنيف</th><th>المبلغ</th><th>الحالة</th><th>العهدة</th></tr>{% for x in recent %}<tr><td>{{x.spend_date}}</td><td>{{x.payee}}</td><td>{{x.description}}</td><td>{{x.category}}</td><td>{{money(x.amount_cents)}}</td><td>{{'معتمد' if x.status=='approved' else ('مرفوض' if x.status=='rejected' else 'معلق')}}</td><td><a href="{{url_for('allowances.detail',advance_id=x.advance_id)}}">#{{x.advance_id}}</a></td></tr>{% else %}<tr><td colspan="7">لا توجد مصروفات بعد.</td></tr>{% endfor %}</table></div></div>'''

@bp.route('/')
def home():
    with db() as c:
        employee=select_employee(c)
        if not manager_like() and not employee:return redirect(url_for('.select'))
        if employee:
            advances=c.execute('SELECT a.*,e.name FROM staff_advances a JOIN employees e ON e.id=a.employee_id WHERE a.employee_id=? ORDER BY a.id DESC',(employee['id'],)).fetchall()
        else:
            advances=c.execute('SELECT a.*,e.name FROM staff_advances a JOIN employees e ON e.id=a.employee_id ORDER BY a.id DESC').fetchall()
        items=[dict(a,remaining=summary(c,a['id'])[0],spent=summary(c,a['id'])[1],returns=summary(c,a['id'])[2]) for a in advances]
        employees=c.execute('SELECT id,name FROM employees WHERE active=1 ORDER BY name').fetchall()
        balance=employee_balance(c,employee['id']) if employee else None
    if employee:
        return page('الرئيسية – إجمالي العهد',STAFF_HOME,employee=employee,balance=balance,items=items,money=money)
    totals={}
    for a in items:
        row=totals.setdefault(a['employee_id'],{'name':a['name'],'count':0,'received':0,'spent':0,'returns':0,'remaining':0})
        row['count']+=1;row['received']+=a['amount_cents'];row['spent']+=a['spent'];row['returns']+=a['returns'];row['remaining']+=a['remaining']
    employee_totals=sorted(totals.values(),key=lambda x:(-x['remaining'],x['name']))
    grand_total={k:sum(x[k] for x in employee_totals) for k in ('count','received','spent','returns','remaining')}
    return page('عهد الموظفين','''<div class="card"><div class="actions"><a class="btn secondary" href="{{url_for('main_sections')}}">الرئيسية</a>{% if not manager %}<a class="btn secondary" href="{{url_for('allowances.select')}}">تغيير الموظف المختار</a>{% endif %}</div><p class="muted">تُخصم العهدة من الخزينة الرئيسية <strong>مرة واحدة عند التسليم</strong>. مصروفات الموظف تُسجّل في تفاصيل العهدة دون خصم جديد من الخزينة الرئيسية. الرصيد المتاح لا يشمل المصروفات المعلقة أو المعتمدة.</p></div>
    {% if manager and pending_staff_count is defined and pending_staff_count() %}<div class="alert">عدد طلبات الموظفين بانتظار قرارك: {{pending_staff_count()}}. <a href="{{url_for('staff_requests.manager')}}">فتح طلبات الموظفين للاعتماد</a></div>{% endif %}
    {% if manager %}<div class="card"><h2>تسليم عهدة جديدة لموظف</h2><form method="post" action="{{url_for('allowances.give')}}" class="fields"><div><label>الموظف</label><select name="employee_id" required>{% for e in employees %}<option value="{{e.id}}">{{e.name}}</option>{% endfor %}</select></div><div><label>التاريخ</label><input type="date" name="paid_date" value="{{today}}" required></div><div><label>قيمة العهدة (جنيه)</label><input type="number" name="amount" min="0.01" step="0.01" required></div><div><label>رقم إذن الصرف</label><input name="voucher"></div><div><label>ملاحظات</label><input name="note"></div><div><button class="btn">تسجيل التسليم وخصمه من الخزينة الرئيسية</button></div></form></div>{% endif %}
    {% if employee_totals %}<div class="card"><h2>إجمالي العهد لكل موظف</h2><p class="muted">المتبقي هنا مجموع أرصدة كل عهد الموظف. تظل كل عهدة مستقلة في السجل أدناه، ويُسجل كل مصروف على عهدة واحدة.</p><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>عدد العهد</th><th>إجمالي المستلم</th><th>إجمالي المنصرف/المحجوز</th><th>إجمالي المرتجع</th><th>إجمالي المتبقي مع الموظف</th></tr></thead><tbody>{% for x in employee_totals %}<tr><td>{{x.name}}</td><td>{{x.count}}</td><td>{{money(x.received)}}</td><td>{{money(x.spent)}}</td><td>{{money(x.returns)}}</td><td><strong>{{money(x.remaining)}}</strong></td></tr>{% endfor %}</tbody>{% if manager and employee_totals|length>1 %}<tfoot><tr><th>الإجمالي العام</th><th>{{grand_total.count}}</th><th>{{money(grand_total.received)}}</th><th>{{money(grand_total.spent)}}</th><th>{{money(grand_total.returns)}}</th><th>{{money(grand_total.remaining)}}</th></tr></tfoot>{% endif %}</table></div></div>{% endif %}
    <div class="card"><h2>سجل العهد</h2><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>التاريخ</th><th>المستلم</th><th>المنصرف/المحجوز</th><th>المرتجع</th><th>المتبقي</th><th>تفاصيل</th></tr></thead><tbody>{% for a in items %}<tr><td>{{a.name}}</td><td>{{a.paid_date}}</td><td>{{money(a.amount_cents)}}</td><td>{{money(a.spent)}}</td><td>{{money(a.returns)}}</td><td>{{money(a.remaining)}}</td><td><a href="{{url_for('allowances.detail',advance_id=a.id)}}">فتح العهدة</a></td></tr>{% else %}<tr><td colspan="7">لا توجد عهد مسجلة.</td></tr>{% endfor %}</tbody></table></div></div>''',items=items,employee_totals=employee_totals,grand_total=grand_total,employees=employees,manager=manager_like(),today=date.today().isoformat(),money=money)

@bp.route('/give',methods=['POST'])
def give():
    require_manager()
    try:amount=cents(request.form.get('amount'));eid=int(request.form.get('employee_id'));paid_date=date.fromisoformat(request.form.get('paid_date'))
    except (ValueError,TypeError):abort(400)
    with db() as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            employee=c.execute('SELECT name FROM employees WHERE id=? AND active=1',(eid,)).fetchone()
            if not employee:abort(400)
            month=get_month(c,paid_date.year,paid_date.month,True)
            amt=amount/100
            cur=c.execute('''INSERT INTO cash_entries(month_id,entry_date,description,category,cash_in,cash_out,payee,voucher,note)
              VALUES(?,?,?,'عهدة',0,?,?,?,?)''',(month['id'],paid_date.isoformat(),'تسليم عهدة للموظف '+employee['name'],amt,employee['name'],request.form.get('voucher',''),request.form.get('note','')))
            c.execute('INSERT INTO staff_advances(employee_id,amount_cents,paid_date,cash_entry_id,voucher,note) VALUES(?,?,?,?,?,?)',(eid,amount,paid_date.isoformat(),cur.lastrowid,request.form.get('voucher',''),request.form.get('note','')))
            c.commit()
        except BaseException:c.rollback();raise
    flash('تم تسليم العهدة وتسجيل خصم واحد فقط بالخزينة الرئيسية.')
    return redirect(url_for('.home'))

@bp.route('/expense',methods=['GET','POST'])
def add_expense():
    if session.get('role')!='staff':return redirect(url_for('.home'))
    with db() as c:
        employee=select_employee(c)
        if not employee:return redirect(url_for('.select'))
        if request.method=='POST':
            try:amount=cents(request.form.get('amount'));day=date.fromisoformat(request.form.get('spend_date',''))
            except ValueError:abort(400)
            payee=request.form.get('payee','').strip();category=request.form.get('category','').strip();description=request.form.get('description','').strip()
            if not all([payee,category,description]):abort(400)
            invoice=request.form.get('invoice','');note=request.form.get('note','')
            try:
                c.execute('BEGIN IMMEDIATE')
                balance=employee_balance(c,employee['id'])
                if amount>balance['remaining']:
                    c.rollback();flash('رفض الحفظ: المصروف يتجاوز إجمالي المتاح للصرف.');return redirect(url_for('.add_expense'))
                parts=[];left=amount
                for advance in balance['advances']:
                    used=min(left,advance['remaining'])
                    if used>0:parts.append((advance['id'],used));left-=used
                    if not left:break
                split_note=f'جزء من مصروف إجماليه {money(amount)} جنيه' if len(parts)>1 else ''
                for advance_id,part in parts:
                    c.execute('''INSERT INTO staff_spending(advance_id,spend_date,payee,category,description,invoice,amount_cents,note) VALUES(?,?,?,?,?,?,?,?)''',(advance_id,day.isoformat(),payee,category,description,invoice,part,' - '.join(x for x in (note,split_note) if x)))
                c.commit()
            except BaseException:c.rollback();raise
            flash('تم حفظ المصروف، وهو قيد مراجعة المدير.' if len(parts)==1 else f'تم حفظ المصروف وتوزيعه على {len(parts)} عهد، وهو قيد مراجعة المدير.')
            return redirect(url_for('.add_expense'))
        balance=employee_balance(c,employee['id'])
        recent=c.execute('''SELECT s.* FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id
            WHERE a.employee_id=? ORDER BY s.spend_date DESC,s.id DESC LIMIT 30''',(employee['id'],)).fetchall()
    return page('إضافة مصروف',EXPENSE_PAGE,employee=employee,balance=balance,recent=recent,today=date.today().isoformat(),money=money)

@bp.route('/<int:advance_id>',methods=['GET','POST'])
def detail(advance_id):
    with db() as c:
        advance=c.execute('SELECT a.*,e.name FROM staff_advances a JOIN employees e ON e.id=a.employee_id WHERE a.id=?',(advance_id,)).fetchone()
        if not advance:abort(404)
        if not manager_like() and session.get('staff_employee')!=advance['employee_id']:abort(403)
        if request.method=='POST':
            try:amount=cents(request.form.get('amount'));day=date.fromisoformat(request.form.get('spend_date'));payee=request.form.get('payee','').strip();category=request.form.get('category','').strip();description=request.form.get('description','').strip()
            except ValueError:abort(400)
            if not all([payee,category,description]):abort(400)
            try:
                c.execute('BEGIN IMMEDIATE')
                available,_,_=summary(c,advance_id)
                if amount>available:
                    c.rollback();flash('رفض الحفظ: المصروف يتجاوز المبلغ المتبقي في العهدة.');return redirect(url_for('.detail',advance_id=advance_id))
                c.execute('''INSERT INTO staff_spending(advance_id,spend_date,payee,category,description,invoice,amount_cents,note) VALUES(?,?,?,?,?,?,?,?)''',(advance_id,day.isoformat(),payee,category,description,request.form.get('invoice',''),amount,request.form.get('note','')))
                c.commit()
            except BaseException:c.rollback();raise
            flash('تم حفظ المصروف، وهو قيد مراجعة المدير.');return redirect(url_for('.detail',advance_id=advance_id))
        available,spent,returned=summary(c,advance_id)
        transactions=c.execute('SELECT * FROM staff_spending WHERE advance_id=? ORDER BY id DESC',(advance_id,)).fetchall()
        returns=c.execute('SELECT * FROM advance_returns WHERE advance_id=? ORDER BY id DESC',(advance_id,)).fetchall()
        balance=employee_balance(c,advance['employee_id'])
    return page('عهدة: '+advance['name'],'''<div class="grid" style="margin-bottom:16px"><div class="stat"><span>قيمة العهدة</span><b>{{money(advance.amount_cents)}}</b></div><div class="stat"><span>المصروفات (بما فيها المعلقة)</span><b>{{money(spent)}}</b></div><div class="stat"><span>المرتجع</span><b>{{money(returned)}}</b></div><div class="stat"><span>المتبقي من هذه العهدة</span><b>{{money(available)}}</b></div></div>{% if not manager %}<div class="card"><p>إجمالي المتبقي مع الموظف من كل العهد: <strong>{{money(balance.remaining)}}</strong> جنيه</p><div class="actions"><a class="btn" href="{{url_for('allowances.add_expense')}}">إضافة مصروف</a><a class="btn secondary" href="{{url_for('staff_requests.my_requests')}}">طلب عهدة وطلباتي</a></div></div>{% else %}<div class="card"><h2>إضافة مصروف على العهدة</h2><form method="post" class="fields"><div><label>التاريخ</label><input type="date" name="spend_date" value="{{today}}" required></div><div><label>المبلغ</label><input type="number" name="amount" step="0.01" min="0.01" max="{{'%.2f'|format(available/100)}}" required></div><div><label>المستلم أو المورد</label><input name="payee" required></div><div><label>التصنيف</label><input name="category" list="staff-categories" required><datalist id="staff-categories"><option>مستلزمات مكتبية</option><option>كهرباء</option><option>صيانة</option><option>انتقالات</option><option>ضيافة</option><option>مشتريات</option></datalist></div><div><label>تفاصيل ما تم شراؤه / سبب الصرف</label><input name="description" required></div><div><label>رقم الفاتورة</label><input name="invoice"></div><div><label>ملاحظات</label><input name="note"></div><div><button class="btn">حفظ المصروف</button></div></form></div>{% endif %}
    {% if manager %}<div class="card"><h2>إرجاع جزء غير مستخدم إلى الخزينة الرئيسية</h2><form method="post" action="{{url_for('allowances.return_cash',advance_id=advance.id)}}" class="fields"><div><label>المبلغ المرتجع</label><input name="amount" type="number" min="0.01" step="0.01" max="{{'%.2f'|format(available/100)}}" required></div><div><label>تاريخ الإرجاع</label><input name="return_date" type="date" value="{{today}}" required></div><div><label>ملاحظة</label><input name="note"></div><div><button class="btn secondary">تسجيل المرتجع إلى الرئيسية</button></div></form></div>{% endif %}
    <div class="card"><h2>تفصيل الصرف</h2><div class="tablewrap"><table><tr><th>اليوم</th><th>المستلم</th><th>الصنف / البيان</th><th>التصنيف</th><th>المبلغ</th><th>الحالة</th><th>ملاحظات</th>{% if manager %}<th>الاعتماد</th>{% endif %}</tr>{% for x in transactions %}<tr><td>{{x.spend_date}}</td><td>{{x.payee}}</td><td>{{x.description}}</td><td>{{x.category}}</td><td>{{money(x.amount_cents)}}</td><td>{{'معلق' if x.status=='pending' else ('معتمد' if x.status=='approved' else 'مرفوض')}}</td><td>{{x.note}} {{x.review_note}}</td>{% if manager %}<td>{% if x.status=='pending' %}<form method="post" action="{{url_for('allowances.review',spend_id=x.id)}}"><button class="btn" name="decision" value="approved">اعتماد</button> <button class="btn danger" name="decision" value="rejected">رفض</button></form>{% endif %}</td>{% endif %}</tr>{% else %}<tr><td colspan="8">لا توجد مصروفات بعد.</td></tr>{% endfor %}</table></div></div>{% if returns %}<div class="card"><h2>المبالغ المرتجعة</h2>{% for x in returns %}<p>{{x.return_date}} — {{money(x.amount_cents)}} جنيه — {{x.note}}</p>{% endfor %}</div>{% endif %}<div class="actions"><a class="btn secondary" href="{{url_for('allowances.home')}}">العودة للعهد</a><a class="btn secondary" href="{{url_for('allowances.export',advance_id=advance.id)}}">تصدير CSV</a></div>''',advance=advance,balance=balance,transactions=transactions,returns=returns,manager=manager_like(),today=date.today().isoformat(),money=money,available=available,spent=spent,returned=returned)

@bp.route('/review/<int:spend_id>',methods=['POST'])
def review(spend_id):
    require_manager();decision=request.form.get('decision')
    if decision not in ('approved','rejected'):abort(400)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT advance_id,status FROM staff_spending WHERE id=?',(spend_id,)).fetchone()
        if not row or row['status']!='pending':c.rollback();abort(409)
        c.execute('UPDATE staff_spending SET status=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?',(decision,spend_id));c.commit()
    flash('تم تحديث حالة المصروف.')
    if request.form.get('return_to')=='requests':return redirect(url_for('staff_requests.manager'))
    return redirect(url_for('.detail',advance_id=row['advance_id']))

@bp.route('/<int:advance_id>/return',methods=['POST'])
def return_cash(advance_id):
    require_manager()
    try:amount=cents(request.form.get('amount'));day=date.fromisoformat(request.form.get('return_date'))
    except ValueError:abort(400)
    with db() as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            available,_,_=summary(c,advance_id)
            if amount>available:c.rollback();flash('المبلغ المرتجع يتجاوز رصيد العهدة.');return redirect(url_for('.detail',advance_id=advance_id))
            employee=c.execute('SELECT e.name FROM staff_advances a JOIN employees e ON a.employee_id=e.id WHERE a.id=?',(advance_id,)).fetchone()
            month=get_month(c,day.year,day.month,True)
            entry=c.execute("INSERT INTO cash_entries(month_id,entry_date,description,category,cash_in,cash_out,cash_source,note) VALUES(?,?,?,'مرتجع عهدة',?,0,?,?)",(month['id'],day.isoformat(),'استرداد عهدة من '+employee['name'],amount/100,employee['name'],request.form.get('note','')))
            c.execute('INSERT INTO advance_returns(advance_id,amount_cents,return_date,cash_entry_id,note) VALUES(?,?,?,?,?)',(advance_id,amount,day.isoformat(),entry.lastrowid,request.form.get('note','')))
            c.commit()
        except BaseException:c.rollback();raise
    flash('تم تسجيل المرتجع في الخزينة الرئيسية دون تكرار المصروفات.');return redirect(url_for('.detail',advance_id=advance_id))

@bp.route('/<int:advance_id>/export.csv')
def export(advance_id):
    import csv,io
    with db() as c:
        row=c.execute('SELECT employee_id FROM staff_advances WHERE id=?',(advance_id,)).fetchone()
        if not row:abort(404)
        if not manager_like() and session.get('staff_employee')!=row['employee_id']:abort(403)
        items=c.execute('SELECT * FROM staff_spending WHERE advance_id=? ORDER BY spend_date,id',(advance_id,)).fetchall()
    out=io.StringIO();w=csv.writer(out);w.writerow(['التاريخ','المستلم','التصنيف','البيان','رقم الفاتورة','المبلغ','الحالة','ملاحظات'])
    for x in items:w.writerow([x['spend_date'],x['payee'],x['category'],x['description'],x['invoice'],x['amount_cents']/100,x['status'],x['note']])
    return Response('\ufeff'+out.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename=advance_{advance_id}.csv'})
