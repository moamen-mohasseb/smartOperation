"""Employee advances: one transfer from main cash per allocation, itemized spending stays in the employee subledger."""
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import date
from flask import Blueprint, request, session, redirect, url_for, flash, abort, render_template_string, Response
from acl import manager_like
from cash_routes import get_month
from services.common import to_cents
import migrations
from services.custody_service import advance_summary, employee_balance as _employee_balance

bp=Blueprint('allowances',__name__,url_prefix='/advances')
DB=None; page=None

def money(v): return f'{v/100:,.2f}'
def cents(value):
    return to_cents(value)   # ValidationError is a ValueError, so existing `except ValueError` callers still work

def db():
    c=sqlite3.connect(DB,timeout=15,isolation_level=None)
    c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=15000');return c

def setup(database,render):
    global DB,page;DB=database;page=render
    migrations.ensure(database)   # schema: migrations/

def summary(c,adv):
    return advance_summary(c,adv)   # one shared formula (services/custody_service.py)

def employee_balance(c,employee_id):
    return _employee_balance(c,employee_id)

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
    return page('اختيار اسم الموظف – حساب العهد','allowances/select.html',employees=employees,selected=session.get('staff_employee'))

STAFF_HOME='allowances/staff_home.html'

EXPENSE_PAGE='allowances/expense_page.html'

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
    return page('عهد الموظفين','allowances/home.html',items=items,employee_totals=employee_totals,grand_total=grand_total,employees=employees,manager=manager_like(),today=date.today().isoformat(),money=money)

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
    return page('عهدة: '+advance['name'],'allowances/detail.html',advance=advance,balance=balance,transactions=transactions,returns=returns,manager=manager_like(),today=date.today().isoformat(),money=money,available=available,spent=spent,returned=returned)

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
