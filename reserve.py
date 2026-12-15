"""Independent reserve vault; no writes to main cash tables."""
import sqlite3,csv,io
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import date
from flask import Blueprint,request,session,redirect,url_for,flash,abort,Response
from acl import manager_like
from cash_routes import ledger
bp=Blueprint('reserve',__name__,url_prefix='/reserve');DB=None;page=None

def setup(database,render):
 global DB,page;DB=database;page=render
 with db() as c:
  c.executescript('''CREATE TABLE IF NOT EXISTS reserve_settings(id INTEGER PRIMARY KEY CHECK(id=1),opening_cents INTEGER NOT NULL DEFAULT 0,opening_date TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS reserve_entries(id INTEGER PRIMARY KEY,date TEXT NOT NULL,description TEXT NOT NULL,category TEXT NOT NULL DEFAULT '',counterparty TEXT NOT NULL DEFAULT '',voucher TEXT NOT NULL DEFAULT '',received_cents INTEGER NOT NULL DEFAULT 0 CHECK(received_cents>=0),paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents>=0),note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,CHECK((received_cents>0 AND paid_cents=0) OR (paid_cents>0 AND received_cents=0)));CREATE INDEX IF NOT EXISTS ix_reserve_date ON reserve_entries(date,id);''')

def db():
 c=sqlite3.connect(DB,timeout=15);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');return c

def amt(x,allow_negative=False):
 try:
  n=Decimal(str(x).strip());
  if not n.is_finite() or abs(n)>Decimal('100000000') or (n<0 and not allow_negative):raise ValueError()
  return int((n*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
 except (InvalidOperation,ValueError,TypeError):raise ValueError('مبلغ غير صالح')

def f(n):return f'{n/100:,.2f}'
def manager():
 if not manager_like():abort(403)

def primary_balance(c):
 """Main treasury CURRENT balance = closing balance of the current settlement period (same figure as the treasury
 statement). Falls back to the latest saved month only when the settlement statement is not configured."""
 try:
  from settlements import build_chain
  chain=build_chain(c)
  if chain:return round(chain[-1]['closing']*100)
 except Exception:pass
 m=c.execute('SELECT * FROM cash_months ORDER BY year DESC,month DESC LIMIT 1').fetchone()
 if not m:return 0
 row=c.execute('SELECT COALESCE(SUM(cash_in-cash_out),0) total FROM cash_entries WHERE month_id=?',(m['id'],)).fetchone()
 return round((m['opening']+row['total'])*100)

@bp.route('/',methods=['GET','POST'])
def home():
 manager()
 with db() as c:
  if request.method=='POST':
   action=request.form.get('action')
   try:
    if action=='opening':
     n=amt(request.form.get('opening'),True);day=date.fromisoformat(request.form.get('opening_date'))
     if c.execute('SELECT COUNT(*) x FROM reserve_entries').fetchone()['x']>0 and c.execute('SELECT 1 FROM reserve_settings').fetchone():
      flash('لا يمكن تعديل الافتتاحي بعد وجود حركات. أضف حركة تسوية موثقة بدلاً من ذلك.');return redirect(url_for('.home'))
     c.execute('INSERT INTO reserve_settings(id,opening_cents,opening_date) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET opening_cents=excluded.opening_cents, opening_date=excluded.opening_date',(n,day.isoformat()))
    elif action=='entry':
     day=date.fromisoformat(request.form.get('entry_date'));description=request.form.get('description','').strip()
     if not description:abort(400)
     inc=amt(request.form.get('received','0'));out=amt(request.form.get('paid','0'))
     if (inc>0)==(out>0):flash('يجب إدخال مبلغ وارد أو منصرف فقط.');return redirect(url_for('.home'))
     c.execute('INSERT INTO reserve_entries(date,description,category,counterparty,voucher,received_cents,paid_cents,note) VALUES(?,?,?,?,?,?,?,?)',(day.isoformat(),description,request.form.get('category',''),request.form.get('counterparty',''),request.form.get('voucher',''),inc,out,request.form.get('note','')))
    else:abort(400)
   except ValueError:abort(400)
   c.commit();flash('تم الحفظ داخل الخزينة المجنبة فقط.');return redirect(url_for('.home'))
  setting=c.execute('SELECT * FROM reserve_settings WHERE id=1').fetchone()
  original=setting['opening_cents'] if setting else 0
  transactions=c.execute('SELECT * FROM reserve_entries ORDER BY date,id').fetchall()
  running=original;rows=[];totalin=totalout=0
  for x in transactions:
   running+=x['received_cents']-x['paid_cents'];totalin+=x['received_cents'];totalout+=x['paid_cents'];rows.append((x,running))
  main=primary_balance(c)
 return page('الخزينة المجنبة – حساب مستقل','''<div class="card"><p class="muted">هذه الخزينة مستقلة تمامًا عن الرئيسية: إضافة الوارد أو المنصرف هنا لا تنشئ حركة بالخزينة الرئيسية. الإجمالي المعروض معلوماتي فقط ولا يمثل عملية تحويل.</p></div><div class="grid"><div class="stat"><span>رصيد افتتاحي للمجنب</span><b>{{f(opening)}}</b></div><div class="stat"><span>وارد المجنب</span><b>{{f(inc)}}</b></div><div class="stat"><span>منصرف المجنب</span><b>{{f(out)}}</b></div><div class="stat"><span>متبقي المجنب</span><b>{{f(balance)}}</b></div></div><div class="card"><h2>مقارنة الأرصدة</h2><div class="grid"><div class="stat"><span>رصيد الخزينة المجنبة</span><b>{{f(balance)}}</b></div><div class="stat"><span>الرصيد الحالي للخزينة الرئيسية</span><b>{{f(main)}}</b></div><div class="stat"><span>المجموع المعلوماتي</span><b>{{f(balance+main)}}</b></div></div><p class="muted">الرصيد الرئيسي هو الرصيد الحالي للفترة الجارية في كشف التسوية (وليس رصيد شهر). إجمالي الرصيدين معلوماتي ولا يُرحّل لأي دفتر.</p></div>
 {% if not setting %}<div class="card"><h2>تأسيس الخزينة المجنبة</h2><form method="post" class="fields"><input type="hidden" name="action" value="opening"><div><label>رصيد أول المدة</label><input name="opening" type="number" step="0.01" value="0" required></div><div><label>التاريخ</label><input name="opening_date" type="date" value="{{today}}" required></div><div><button class="btn">تأسيس الرصيد</button></div></form></div>{% endif %}
 <div class="card"><h2>تسجيل حركة جديدة</h2><form method="post" class="fields"><input type="hidden" name="action" value="entry"><div><label>التاريخ</label><input name="entry_date" type="date" value="{{today}}" required></div><div><label>البيان</label><input name="description" required></div><div><label>التصنيف</label><input name="category"></div><div><label>من / إلى</label><input name="counterparty"></div><div><label>رقم الإذن</label><input name="voucher"></div><div><label>وارد</label><input name="received" type="number" step="0.01" min="0" value="0"></div><div><label>منصرف</label><input name="paid" type="number" step="0.01" min="0" value="0"></div><div><label>ملاحظات</label><input name="note"></div><div><button class="btn">حفظ حركة المجنب</button></div></form></div>
 <div class="card"><div class="actions"><h2>كشف المجنب</h2><a class="btn secondary" href="{{url_for('reserve.export')}}">تصدير CSV</a></div><div class="tablewrap"><table><tr><th>التاريخ</th><th>البيان</th><th>التصنيف</th><th>المتعامل</th><th>وارد</th><th>منصرف</th><th>الرصيد</th><th>ملاحظة</th></tr>{% for x,r in rows %}<tr><td>{{x.date}}</td><td>{{x.description}}</td><td>{{x.category}}</td><td>{{x.counterparty}}</td><td>{{f(x.received_cents)}}</td><td>{{f(x.paid_cents)}}</td><td>{{f(r)}}</td><td>{{x.note}}</td></tr>{% else %}<tr><td colspan="8">لا توجد حركات حتى الآن.</td></tr>{% endfor %}</table></div></div>''',setting=setting,opening=original,inc=totalin,out=totalout,balance=running,main=main,rows=rows,f=f,today=date.today().isoformat())

@bp.route('/export.csv')
def export():
 manager()
 with db() as c:entries=c.execute('SELECT * FROM reserve_entries ORDER BY date,id').fetchall()
 stream=io.StringIO();w=csv.writer(stream);w.writerow(['التاريخ','البيان','التصنيف','المتعامل','رقم الإذن','وارد','منصرف','ملاحظات'])
 for x in entries:w.writerow([x['date'],x['description'],x['category'],x['counterparty'],x['voucher'],x['received_cents']/100,x['paid_cents']/100,x['note']])
 return Response('\ufeff'+stream.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=reserve_cash.csv'})
