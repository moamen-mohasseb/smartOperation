"""Read-only staff cash views and manager-reviewed employee requests."""
import secrets, sqlite3, calendar, json
from datetime import date, datetime
from flask import Blueprint, request, session, redirect, url_for, abort, flash
from acl import manager_like
from allowances import cents, select_employee, summary, employee_balance
from cash_routes import get_month
import migrations
from services import Conflict, NotFound, ValidationError
from services.custody_service import decide_advance_request
from services.cancellation_service import review_request

bp=Blueprint('staff_requests',__name__,url_prefix='/staff-cash')
DB=None; page=None

def db():
    c=sqlite3.connect(DB,timeout=20,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA busy_timeout=20000')
    return c

def setup(database,render):
    """Wire the blueprint. Table/column changes live in migrations/ (run once at start-up), never here or inside a request."""
    global DB,page
    DB=database;page=render
    migrations.ensure(database)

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
        totals=c.execute('''SELECT COALESCE(SUM(e.cash_in),0) i,COALESCE(SUM(e.cash_out),0) o FROM cash_entries e
            JOIN cash_months m ON m.id=e.month_id WHERE m.year=? AND m.month=?''',(year,month)).fetchone()
        cash_month=c.execute('SELECT opening FROM cash_months WHERE year=? AND month=?',(year,month)).fetchone()
        available=employee_balance(c,employee['id'])['remaining']   # same formula as every other screen
    return page('الخزينة والمصروفات – عرض فقط','staff_requests/home.html',employee=employee,year=year,month=month,monthly=monthly,movements=movements,totals=totals,opening=cash_month['opening'] if cash_month else 0,token=csrf(),money=money,cash_money=cash_money,expense_total=sum(x['amount_cents'] for x in monthly if x['status']!='rejected'),available=available)

@bp.get('/requests')
def my_requests():
    if role()=='manager':return redirect(url_for('.manager'))
    with db() as c:
        employee=current(c)
        if not employee:return redirect(url_for('allowances.select'))
        balance=employee_balance(c,employee['id'])
        requests=c.execute('SELECT * FROM staff_cash_requests WHERE employee_id=? ORDER BY id DESC LIMIT 50',(employee['id'],)).fetchall()
    return page('طلب عهدة وطلباتي','staff_requests/my_requests.html',employee=employee,balance=balance,requests=requests,money=money,token=csrf())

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
            target=c.execute('SELECT * FROM cash_entries WHERE id=?',(target_id,)).fetchone();target_type='cash'
        else:
            target=c.execute("""SELECT s.* FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id
                WHERE s.id=? AND a.employee_id=?""",(target_id,employee['id'])).fetchone();target_type='spending'
        if not target:abort(404)
        snapshot=json.dumps({k:target[k] for k in target.keys()},ensure_ascii=False,default=str)
        c.execute("""INSERT INTO staff_cash_requests(employee_id,kind,spending_id,cash_entry_id,note,target_type,target_id,target_snapshot)
            VALUES(?,?,?,?,?,?,?,?)""",(employee['id'],'review',target_id if has_spending else None,target_id if has_cash else None,note,target_type,target_id,snapshot))
    flash('تم إرسال طلب مراجعة الحركة إلى المدير دون تعديل البيانات أو الأرصدة.')
    return redirect(url_for('.home'))

@bp.get('/manager')
def manager():
    if role()!='manager':abort(403)
    with db() as c:
        items=c.execute('''SELECT r.*,e.name employee_name,
                ce.entry_date cash_date,ce.voucher cash_voucher,ce.description cash_description,
                ce.cash_in cash_in,ce.cash_out cash_out,ce.category cash_category,ce.payee cash_payee,
                ce.note cash_note,s.spend_date spending_date,s.payee spending_payee,
                s.category spending_category,s.description spending_description_full,
                s.invoice spending_invoice,s.amount_cents spending_amount,s.status spending_status
            FROM staff_cash_requests r JOIN employees e ON e.id=r.employee_id
            LEFT JOIN staff_spending s ON s.id=COALESCE(r.spending_id,CASE WHEN r.target_type='spending' THEN r.target_id END)
            LEFT JOIN cash_entries ce ON ce.id=COALESCE(r.cash_entry_id,CASE WHEN r.target_type='cash' THEN r.target_id END)
            ORDER BY (r.status='pending') DESC,r.id DESC LIMIT 300''').fetchall()
        pending_spending=c.execute('''SELECT s.*,a.id advance_no,e.name employee_name FROM staff_spending s
            JOIN staff_advances a ON a.id=s.advance_id JOIN employees e ON e.id=a.employee_id
            WHERE s.status='pending' ORDER BY s.spend_date,s.id''').fetchall()
    pending_advances=[x for x in items if x['status']=='pending' and x['kind']=='advance']
    pending_reviews=[x for x in items if x['status']=='pending' and x['kind']=='review']
    return page('طلبات العهد والمراجعة للمدير','staff_requests/manager.html',items=items,pending_spending=pending_spending,pending_advances=pending_advances,pending_reviews=pending_reviews,money=money,cash_money=cash_money,token=csrf())


@bp.get('/manager/review-log')
def review_log():
    if role()!='manager':abort(403)
    with db() as c:
        rows=c.execute('''SELECT l.*,e.name employee_name FROM staff_cash_review_log l LEFT JOIN staff_cash_requests r ON r.id=l.request_id LEFT JOIN employees e ON e.id=r.employee_id ORDER BY l.id DESC LIMIT 500''').fetchall()
    return page('سجل مراجعة طلبات الموظفين','staff_requests/review_log.html',rows=rows)
REVIEW_FIELDS=('entry_date','description','category','voucher','payee','note','cash_in','cash_out','spend_date','invoice','amount')

@bp.post('/manager/<int:request_id>/decide')
def decide(request_id):
    """Thin route: permission + CSRF + input, then the custody service decides (approve creates the treasury expense and the custody)."""
    if role()!='manager':abort(403)
    check_post()
    decision=request.form.get('decision')
    if decision not in ('approved','rejected'):abort(400)
    actor=session.get('account') or session.get('username') or 'المدير'
    with db() as c:
        try:
            decide_advance_request(c,request_id,decision,manager_note=request.form.get('manager_note','').strip()[:1500],actor=actor)
        except NotFound:abort(404)
        except Conflict:abort(409)
        except ValidationError as exc:
            flash(str(exc));return redirect(url_for('.manager'))
    flash('تم تسجيل القرار بنجاح.' if decision=='approved' else 'تم رفض الطلب.')
    return redirect(url_for('.manager'))

@bp.post('/manager/<int:request_id>/review-action')
def review_action(request_id):
    """Thin route: permission + CSRF + input, then services/cancellation_service decides everything in one transaction."""
    if role() != 'manager':
        abort(403)
    check_post()
    action = request.form.get('action', '').strip()
    if action not in ('approve', 'change', 'cancel'):
        abort(400)
    fields = {k: request.form.get(k, '') for k in REVIEW_FIELDS}
    actor = session.get('account') or session.get('username') or 'المدير'
    with db() as c:
        try:
            review_request(c, request_id, action, manager_note=request.form.get('manager_note', ''), actor=actor, fields=fields)
        except NotFound:
            abort(404)
        except Conflict:
            abort(409)
        except ValidationError as exc:
            flash(str(exc))
            return redirect(url_for('.manager'))
    flash({
        'approve': 'تم اعتماد العملية كما هي.',
        'change': 'تم تعديل العملية واعتمادها وتحديث الأرصدة والتسويات.',
        'cancel': 'تم إلغاء العملية وتحديث الأرصدة والتسويات وسجل التدقيق.',
    }[action])
    return redirect(url_for('.manager'))
