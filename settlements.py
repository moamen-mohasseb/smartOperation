"""Treasury statement of consecutive settlement periods (كشف فترات التسوية).

* A period's movements are chosen by their ACTUAL movement date and the settlement date, never by
  the Excel sheet (month_id).  The only use of month_id is a floor: sheets older than the base
  sheet are hidden history (their imported dates are unreliable and must never leak into a period).
* A settlement dated D closes everything after the previous settlement up to and including D.
* Each settlement stores its opening and closing balance; the closing balance is carried
  forward as the opening balance of the next period.
* Original treasury entries are never modified.  Only two small tables are used:
  custody_settlements (markers + saved balances) and cash_period_base (where the statement starts).
"""
import io,secrets,sqlite3
from datetime import date,timedelta
from flask import Blueprint,request,session,redirect,url_for,flash,abort,send_file,render_template, render_template_string,g
from acl import manager_like
from cash_routes import MONTHS,fmoney
import migrations

bp=Blueprint('settlements',__name__,url_prefix='/cash/settlements');DB=None;page=None
STATUS={'pending':'معلق','approved':'معتمد','rejected':'مرفوض'}
AR_FOLD=str.maketrans({'أ':'ا','إ':'ا','آ':'ا','ى':'ي','ة':'ه','ؤ':'و','ئ':'ي'})
DEFAULT_START='2026-10-25'
SNAPSHOT_COLUMNS=(('period_start','TEXT'),('opening','REAL'),('cash_in','REAL'),('manager_out','REAL'),('custody_out','REAL'),('closing','REAL'))

def db():
 c=sqlite3.connect(DB,timeout=30);c.row_factory=sqlite3.Row;return c

def setup(database,render):
 global DB,page;DB=database;page=render
 migrations.ensure(database)   # schema changes live in migrations/, not here
 with db() as c:
  ensure_period_base(c);c.commit()   # default statement start (seed data)

def manager():
 if not manager_like():abort(403)

def viewer():
 # Employees may read settlement pages through the explicitly granted staff_treasury screen.
 if not manager_like() and not getattr(g,'staff_settlement_view',False):abort(403)
def token():
 if 'settle_csrf' not in session:session['settle_csrf']=secrets.token_urlsafe(24)
 return session['settle_csrf']
def check_token():
 if not secrets.compare_digest(request.form.get('csrf',''),token()):abort(400)
def egp(cents):return f'{(cents or 0)/100:,.2f}'
def iso(v):
 try:return date.fromisoformat((v or '').strip()).isoformat()
 except ValueError:return None
# ---------- business logic: services/settlement_service.py, services/custody_service.py, services/common.py ----------
from services import NotFound, ValidationError
from services.common import day_after, day_before, label_text, norm_name
from services.custody_service import employee_balances, update_spending_date
from services.settlement_service import (ensure_period_base, base_row, entries_between, cash_totals, refresh_snapshots, rng, group_spending, staff_report,
                                         build_chain, validate_new, recalculate_settlement_chain, create_settlement, delete_settlement, set_period_base)

def grouped_spending(spending):
 return group_spending(spending)

def form_ints():
 try:return int(request.form.get('label_year','')),int(request.form.get('label_month',''))
 except ValueError:return 0,0

def month_redirect(year,month):
 """Legacy month screen: a month with a settlement shows that report, the current month shows the current period."""
 with db() as c:
  chain=build_chain(c)
  if not chain:return None
  base=base_row(c)
  for p in chain:
   if p['closed'] and (p['year'],p['number'])==(year,month):return redirect(url_for('settlements.detail',sid=p['id']))
  cur=chain[-1]
  if (cur['year'],cur['number'])==(year,month):return redirect(url_for('settlements.current'))
  first=c.execute('SELECT year,month FROM cash_months WHERE id=?',(base['first_month_id'],)).fetchone()
  if first and (year,month)<(first['year'],first['month']):
   flash('الفترات السابقة على '+base['start_date']+' مخفية من الكشف (محفوظة في قاعدة البيانات دون تغيير).');return redirect(url_for('settlements.home'))
 return None

def settle_form_html(cur,today,action=None,day=None,entry_id=None):
 return render_template('settlements/settle_form_html.html',
  action=action or url_for('settlements.settle'),day=day or today.isoformat(),today=today.isoformat(),cur=cur,token=token(),months=list(enumerate(MONTHS,1)),confirm_js=entry_id is None,button='تسوية العهدة' if entry_id is None else 'اعتماد نقطة التسوية')

def base_form_html(base):
 with db() as c:
  months=c.execute('SELECT id,year,month FROM cash_months ORDER BY year,month').fetchall()
 return render_template('settlements/base_form_html.html',b=base,months=months,token=token())

# ---------- pages ----------
@bp.route('/')
def home():
 viewer()
 today=date.today()
 with db() as c:
  chain=build_chain(c);base=base_row(c)
 if not chain:
  return page('كشف فترات التسوية','settlements/home.html',base_form=base_form_html(None),can_edit='settlements_edit' in set(getattr(g,'section_perms',set())))
 cur=chain[-1]
 can_edit='settlements_edit' in set(getattr(g,'section_perms',set()))
 # page() supplies user_perms as a template context value; pass the effective edit flag explicitly below.
 return page('التسويات','settlements/home_2.html',
  chain=chain,cur=cur,today=today,money=fmoney,egp=egp,months=list(enumerate(MONTHS,1)),settle_html=settle_form_html(cur,today),base_form=base_form_html(base),can_edit=can_edit,can_cash_edit='cash_edit' in set(getattr(g,'section_perms',set())))

@bp.route('/base',methods=['POST'])
def base():
 manager();check_token()
 d=iso(request.form.get('start_date'))
 try:opening=round(float(request.form.get('opening','')),2);first=int(request.form.get('first_month_id',''))
 except ValueError:abort(400)
 if not d:abort(400)
 with db() as c:
  try:set_period_base(c,start_date=d,opening=opening,first_month_id=first)
  except ValidationError:abort(400)
 flash('تم ضبط بداية الكشف وإعادة حساب أرصدة التسويات المحفوظة.');return redirect(url_for('settlements.home'))

@bp.route('/period')
def period():
 viewer()
 try:year=int(request.args.get('year',''));month=int(request.args.get('month',''))
 except ValueError:abort(400)
 if not 2000<=year<=2100 or not 1<=month<=12:abort(400)
 r=month_redirect(year,month)
 if r:return r
 flash('لا توجد تسوية مسجلة لشهر '+label_text(year,month)+'.');return redirect(url_for('settlements.home'))

@bp.route('/settle',methods=['POST'])
def settle():
 manager();check_token()
 day=iso(request.form.get('settle_date'));ly,lm=form_ints()
 with db() as c:
  try:create_settlement(c,day=day,label_year=ly,label_month=lm,note=request.form.get('note',''),created_by=session.get('account',''),
                        confirm_pending=request.form.get('confirm_pending')=='1',must_follow_last=True)
  except ValidationError as exc:flash(str(exc));return redirect(url_for('settlements.home'))
 flash('تمت تسوية العهدة رقم '+str(lm)+' ('+label_text(ly,lm)+') بتاريخ '+day+' وتم ترحيل رصيدها للفترة التالية.');return redirect(url_for('settlements.home'))

@bp.route('/mark')
def mark():
 manager()
 today=date.today()
 d_from=iso(request.args.get('from')) or (today-timedelta(days=60)).isoformat()
 d_to=iso(request.args.get('to')) or today.isoformat()
 q=request.args.get('q','').strip()
 with db() as c:
  base=base_row(c)
  floor=base['first_month_id'] if base else 0
  sql='SELECT * FROM cash_entries WHERE cash_out>0 AND month_id>=? AND entry_date>=? AND entry_date<=?';args=[floor,d_from,d_to]
  if q:sql+=' AND (description LIKE ? OR payee LIKE ? OR category LIKE ? OR voucher LIKE ?)';args+=['%'+q+'%']*4
  entries=c.execute(sql+' ORDER BY entry_date DESC,id DESC LIMIT 200',args).fetchall()
  marked={r['cash_entry_id'] for r in c.execute('SELECT cash_entry_id FROM custody_settlements WHERE cash_entry_id IS NOT NULL')}
 return page('تحديد مصروف التسوية','settlements/mark.html',
  entries=entries,marked=marked,d_from=d_from,d_to=d_to,q=q,money=fmoney)

@bp.route('/mark/<int:entry_id>',methods=['GET','POST'])
def mark_confirm(entry_id):
 manager()
 with db() as c:
  base=base_row(c);chain=build_chain(c)
  if not chain:abort(400)
  e=c.execute('SELECT * FROM cash_entries WHERE id=?',(entry_id,)).fetchone()
  if not e or e['cash_out']<=0 or e['month_id']<base['first_month_id']:abort(404)
  if request.method=='POST':
   check_token()
   day=iso(request.form.get('settle_date'));ly,lm=form_ints()
   try:create_settlement(c,day=day,label_year=ly,label_month=lm,note=request.form.get('note',''),created_by=session.get('account',''),
                         cash_entry_id=entry_id,confirm_pending=request.form.get('confirm_pending')=='1')
   except ValidationError as exc:flash(str(exc));return redirect(url_for('settlements.mark_confirm',entry_id=entry_id))
   flash('تم تسجيل تسوية العهدة رقم '+str(lm)+' ('+label_text(ly,lm)+') بتاريخ '+day);return redirect(url_for('settlements.home'))
  day=iso(e['entry_date']) or date.today().isoformat()
  prev=c.execute('SELECT MAX(settle_date) d FROM custody_settlements WHERE settle_date<?',(day,)).fetchone()['d']
  ents=entries_between(c,base,prev,day);t=cash_totals(c,ents)
  opening=base['opening'] if not prev else c.execute('SELECT closing FROM custody_settlements WHERE settle_date=?',(prev,)).fetchone()['closing']
 y,m=int(day[:4]),int(day[5:7])
 return page('تأكيد نقطة التسوية','settlements/mark_confirm.html',
  e=e,day=day,prev=prev,t=t,opening=opening,money=fmoney,form=settle_form_html({'number':m,'year':y},date.today(),action=url_for('settlements.mark_confirm',entry_id=entry_id),day=day,entry_id=entry_id))

def linked_ids():
 with db() as c:return {r[0] for r in c.execute('SELECT cash_entry_id FROM staff_advances WHERE cash_entry_id IS NOT NULL')}

def render_period(p,export_url):
 title=('تسوية رقم %d — %s' if p['closed'] else 'الفترة الجارية رقم %d — %s')%(p['number'],p['label'])
 balance=p['opening'];rows=[]
 for e in p['entries']:
  balance=round(balance+e['cash_in']-e['cash_out'],2);rows.append((e,balance))
 can_edit='settlements_edit' in set(getattr(g,'section_perms',set()))
 return page(title,'settlements/render_period.html',
  p=p,heading=title,rows=rows,s=p['staff'],grouped_spending=grouped_spending(p['staff']['spending']),is_manager=session.get('role')=='manager',export_url=export_url,today=date.today(),money=fmoney,egp=egp,status=STATUS,token=token(),
  linked=linked_ids(),settle_html=settle_form_html(p,date.today()) if not p['closed'] else '')

def chain_period(sid):
 with db() as c:
  chain=build_chain(c)
 if not chain:abort(404)
 if sid is None:return chain[-1]
 for p in chain:
  if p['id']==sid:return p
 abort(404)

@bp.route('/<int:sid>')
def detail(sid):
 viewer();return render_period(chain_period(sid),url_for('settlements.export',sid=sid))

@bp.route('/current')
def current():
 viewer();return render_period(chain_period(None),url_for('settlements.current_export'))

def xlsx_response(name,p):
 from openpyxl import Workbook
 s=p['staff'];wb=Workbook();ws=wb.active;ws.title='ملخص';ws.sheet_view.rightToLeft=True
 ws.append([('تسوية رقم %d'%p['number']) if p['closed'] else ('الفترة الجارية رقم %d'%p['number']),p['label']]);ws.append(['من',p['start'],'إلى',p['end'] or 'مفتوحة']);ws.append([])
 for k,v in (('رصيد أول المدة',p['opening']),('إجمالي الوارد',p['cash_in']),('إجمالي المنصرف',p['cash_out']),('منه: مصروفات المدير',p['manager_out']),('منه: عهد الموظفين',p['custody_out']),('رصيد آخر المدة',p['closing']),('مصروفات المدير',p['manager_out']),('مصروفات الموظفين (معتمد + معلق)',p['staff_spent']),('إجمالي المصروفات الفعلية',p['actual_expenses']),('المتبقي لدى الموظفين',p['staff_remaining']),('مصروفات الموظفين الفعلية معتمدة',s['totals']['approved']/100),('مصروفات الموظفين الفعلية معلقة',s['totals']['pending']/100)):ws.append([k,v])
 w=wb.create_sheet('الحركات');w.sheet_view.rightToLeft=True;w.append(['التاريخ','رقم الإذن','البيان','البند','المستلم','وارد','منصرف','الرصيد']);bal=p['opening']
 for e in p['entries']:
  bal=round(bal+e['cash_in']-e['cash_out'],2);w.append([e['entry_date'],e['voucher'],e['description'],e['category'],e['payee'],e['cash_in'],e['cash_out'],bal])
 w=wb.create_sheet('مصروفات الموظفين');w.sheet_view.rightToLeft=True;w.append(['التاريخ','الموظف','المستفيد','البند','البيان','المبلغ','الحالة'])
 for x in s['spending_grouped']:w.append([x['spend_date'],x['employee'],x['payee'],x['category'],x['description'],x['amount_cents']/100,STATUS[x['status']]])
 w=wb.create_sheet('أرصدة الموظفين');w.sheet_view.rightToLeft=True;w.append(['الموظف','المسلّم','المصروف','المرتجع','المتبقي'])
 for b in s['balances']:w.append([b['name'],b['handed']/100,b['spent']/100,b['returned']/100,b['remaining']/100])
 out=io.BytesIO();wb.save(out);out.seek(0)
 return send_file(out,as_attachment=True,download_name=name,mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@bp.route('/<int:sid>.xlsx')
def export(sid):
 viewer();p=chain_period(sid)
 return xlsx_response(f"settlement_{p['year']}-{p['number']:02d}.xlsx",p)

@bp.route('/current.xlsx')
def current_export():
 viewer();p=chain_period(None)
 return xlsx_response(f"current_period_{p['year']}-{p['number']:02d}.xlsx",p)

@bp.route('/spending/<int:spend_id>/date',methods=['POST'])
def update_spending_date_route(spend_id):
 manager();check_token()
 try:ids=[int(x) for x in request.form.get('spend_ids','').split(',') if x.strip()] or [spend_id]
 except ValueError:abort(400)
 if spend_id not in ids:abort(400)
 with db() as c:
  try:n=update_spending_date(c,ids,request.form.get('spend_date',''),actor=session.get('account',''))
  except ValidationError as exc:flash(str(exc));n=None
  except NotFound:abort(404)
 if n:flash('تم تحديث تاريخ المصروف وإعادة توزيعه على فترات التسوية.')
 sid=request.form.get('return_sid','')
 return redirect(url_for('settlements.detail',sid=int(sid)) if sid.isdigit() else url_for('settlements.current'))

@bp.route('/<int:sid>/delete',methods=['POST'])
def delete(sid):
 manager();check_token()
 with db() as c:
  try:delete_settlement(c,sid)
  except NotFound:abort(404)
 flash('تم حذف نقطة التسوية فقط؛ لم تتغير حركات الخزينة، وأُعيد ترحيل أرصدة الفترات التالية.');return redirect(url_for('settlements.home'))
