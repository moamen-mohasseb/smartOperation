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
from flask import Blueprint,request,session,redirect,url_for,flash,abort,send_file,render_template_string,g
from acl import manager_like
from cash_routes import MONTHS,fmoney

bp=Blueprint('settlements',__name__,url_prefix='/cash/settlements');DB=None;page=None
STATUS={'pending':'معلق','approved':'معتمد','rejected':'مرفوض'}
AR_FOLD=str.maketrans({'أ':'ا','إ':'ا','آ':'ا','ى':'ي','ة':'ه','ؤ':'و','ئ':'ي'})
DEFAULT_START='2026-10-25'
SNAPSHOT_COLUMNS=(('period_start','TEXT'),('opening','REAL'),('cash_in','REAL'),('manager_out','REAL'),('custody_out','REAL'),('closing','REAL'))

def db():
 c=sqlite3.connect(DB,timeout=30);c.row_factory=sqlite3.Row;return c

def setup(database,render):
 global DB,page;DB=database;page=render
 with db() as c:
  c.executescript('''CREATE TABLE IF NOT EXISTS custody_settlements(id INTEGER PRIMARY KEY,settle_date TEXT NOT NULL,cash_entry_id INTEGER,label_year INTEGER NOT NULL,label_month INTEGER NOT NULL,note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,created_by TEXT NOT NULL DEFAULT '');
   CREATE UNIQUE INDEX IF NOT EXISTS idx_custody_settlements_date ON custody_settlements(settle_date);
   CREATE TABLE IF NOT EXISTS cash_period_base(id INTEGER PRIMARY KEY CHECK(id=1),start_date TEXT NOT NULL,opening REAL NOT NULL,first_month_id INTEGER NOT NULL,note TEXT NOT NULL DEFAULT '');''')
  have={r['name'] for r in c.execute('PRAGMA table_info(custody_settlements)')}
  for name,kind in SNAPSHOT_COLUMNS:
   if name not in have:c.execute(f'ALTER TABLE custody_settlements ADD COLUMN {name} {kind}')
  try:c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_custody_settlements_label ON custody_settlements(label_year,label_month)')
  except sqlite3.IntegrityError:pass   # old duplicate labels: the code below still refuses new duplicates
  try:
   if not c.execute('SELECT 1 FROM cash_period_base').fetchone():
    m=c.execute('SELECT * FROM cash_months WHERE year=2026 AND month=11').fetchone()
    if m:c.execute('INSERT INTO cash_period_base(id,start_date,opening,first_month_id,note) VALUES(1,?,?,?,?)',(DEFAULT_START,m['opening'],m['id'],'بداية الكشف: رصيد أول مدة نوفمبر 2026'))
   refresh_snapshots(c,only_missing=True)   # migrate settlements created by the earlier version
  except sqlite3.OperationalError:pass
  c.commit()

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
def day_after(d):return (date.fromisoformat(d)+timedelta(days=1)).isoformat()
def day_before(d):return (date.fromisoformat(d)-timedelta(days=1)).isoformat()
def label_text(y,m):return f'{MONTHS[m-1]} {y}'
def norm_name(n):return ' '.join((n or '').split()).translate(AR_FOLD)

# ---------- base + movements ----------
def base_row(c):return c.execute('SELECT * FROM cash_period_base WHERE id=1').fetchone()

def entries_between(c,base,prev_end,end):
 """Movements by ACTUAL date: (prev_end, end]; the first period starts at the base date (inclusive)."""
 w=['month_id>=?'];a=[base['first_month_id']]
 if prev_end:w.append('entry_date>?');a.append(prev_end)
 else:w.append('entry_date>=?');a.append(base['start_date'])
 if end:w.append('entry_date<=?');a.append(end)
 return c.execute('SELECT * FROM cash_entries WHERE '+' AND '.join(w)+' ORDER BY entry_date,id',a).fetchall()

def cash_totals(c,entries):
 linked={r[0] for r in c.execute('SELECT cash_entry_id FROM staff_advances WHERE cash_entry_id IS NOT NULL')}
 cin=sum(e['cash_in'] for e in entries);out=sum(e['cash_out'] for e in entries)
 custody=sum(e['cash_out'] for e in entries if e['id'] in linked or e['category']=='عهدة')
 return {'cash_in':round(cin,2),'cash_out':round(out,2),'custody_out':round(custody,2),'manager_out':round(out-custody,2)}

def refresh_snapshots(c, only_missing=False, from_date=None):
    base = base_row(c)
    if not base:
        return
    opening = round(float(base['opening'] or 0), 2)
    prev = None
    for s in c.execute('SELECT * FROM custody_settlements ORDER BY settle_date, id').fetchall():
        t = cash_totals(c, entries_between(c, base, prev, s['settle_date']))
        need = (s['closing'] is None) if only_missing else (from_date is None or s['settle_date'] >= from_date)
        if need:
            closing = round(opening + t['cash_in'] - t['cash_out'], 2)
            c.execute(
                """UPDATE custody_settlements
                   SET period_start=?, opening=?, cash_in=?, manager_out=?, custody_out=?, closing=?
                   WHERE id=?""",
                (
                    day_after(prev) if prev else base['start_date'],
                    opening,
                    t['cash_in'],
                    t['manager_out'],
                    t['custody_out'],
                    closing,
                    s['id'],
                ),
            )
        else:
            # حتى إذا لم يُعد حساب هذه الفترة، يجب أن يبدأ الرصيد التالي من إغلاقها الصحيح
            closing = round(opening + t['cash_in'] - t['cash_out'], 2) if s['closing'] is None else float(s['closing'])
        opening = closing
        prev = s['settle_date']

# ---------- employees (kept separate from the manager's own expenses) ----------
def rng(col,start,end):
 sql=[];args=[]
 if start:sql.append(col+'>?');args.append(start)
 if end:sql.append(col+'<=?');args.append(end)
 return (' AND '.join(sql) or '1=1'),args

def employee_balances(c, end):
    cond = lambda col: (' AND ' + col + '<=?') if end else ''
    ea = [end] if end else []

    handed = {
        r['i']: (r['v'] or 0)
        for r in c.execute(
            'SELECT a.employee_id i, COALESCE(SUM(a.amount_cents),0) v FROM staff_advances a WHERE 1=1'
            + cond('a.paid_date') + ' GROUP BY a.employee_id',
            ea,
        )
    }
    spent = {
        r['i']: (r['v'] or 0)
        for r in c.execute(
            "SELECT a.employee_id i, COALESCE(SUM(s.amount_cents),0) v FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id WHERE s.status<>'rejected'"
            + cond('s.spend_date') + ' GROUP BY a.employee_id',
            ea,
        )
    }
    returned = {
        r['i']: (r['v'] or 0)
        for r in c.execute(
            'SELECT a.employee_id i, COALESCE(SUM(r.amount_cents),0) v FROM advance_returns r JOIN staff_advances a ON a.id=r.advance_id WHERE 1=1'
            + cond('r.return_date') + ' GROUP BY a.employee_id',
            ea,
        )
    }
    names = {r['id']: r['name'] for r in c.execute('SELECT id, name FROM employees')}
    merged = {}
    all_emp_ids = set(handed.keys()) | set(spent.keys()) | set(returned.keys())
    for i in all_emp_ids:
        key = norm_name(names.get(i, '—'))
        row = merged.setdefault(
            key, {'name': names.get(i, '—'), 'handed': 0, 'spent': 0, 'returned': 0}
        )
        row['handed'] += handed.get(i, 0)
        row['spent'] += spent.get(i, 0)
        row['returned'] += returned.get(i, 0)

    out = sorted(merged.values(), key=lambda r: r['name'])
    for r in out:
        r['remaining'] = r['handed'] - r['spent'] - r['returned']
    return out
  
def group_spending(rows):
 """One line per real operation: the same date/employee/payee/item/description/status is shown once with the summed
 amount, even when it was split automatically across two custodies. Totals are never changed by this grouping."""
 groups={}
 for x in rows:
  key=tuple(norm_name(str(x[k] or '')) for k in ('spend_date','employee','payee','category','description','invoice','status'))
  g=groups.get(key)
  if not g:
   g=groups[key]={'spend_date':x['spend_date'],'employee':x['employee'],'payee':x['payee'],'category':x['category'],'description':x['description'],'invoice':x['invoice'],'status':x['status'],'amount_cents':0,'parts':[]}
  g['amount_cents']+=x['amount_cents'];g['parts'].append(x['amount_cents'])
 return list(groups.values())

def staff_report(c,start,end):
 w,a=rng('a.paid_date',start,end)
 advances=c.execute('SELECT a.*,e.name employee FROM staff_advances a JOIN employees e ON e.id=a.employee_id WHERE '+w+' ORDER BY a.paid_date,a.id',a).fetchall()
 w,a=rng('s.spend_date',start,end)
 spending=c.execute('SELECT s.*,e.name employee FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id JOIN employees e ON e.id=a.employee_id WHERE '+w+' ORDER BY s.spend_date,s.id',a).fetchall()
 w,a=rng('r.return_date',start,end)
 returns=c.execute('SELECT r.*,e.name employee FROM advance_returns r JOIN staff_advances a ON a.id=r.advance_id JOIN employees e ON e.id=a.employee_id WHERE '+w+' ORDER BY r.return_date,r.id',a).fetchall()
 t={'handed':sum(x['amount_cents'] for x in advances),'returned':sum(x['amount_cents'] for x in returns)}
 for k in STATUS:t[k]=sum(x['amount_cents'] for x in spending if x['status']==k)
 t['pending_count']=sum(1 for x in spending if x['status']=='pending')
 grouped=group_spending(spending)
 t['pending_ops']=sum(1 for x in grouped if x['status']=='pending')
 return {'advances':advances,'spending':spending,'spending_grouped':grouped,'returns':returns,'totals':t,'balances':employee_balances(c,end)}

# ---------- the chain of periods ----------
def build_chain(c):
 """Closed periods (saved balances) followed by the current period; None when no base is set."""
 base=base_row(c)
 if not base:return None
 chain=[];prev=None;opening=base['opening']
 floor=day_before(base['start_date'])
 for s in c.execute('SELECT * FROM custody_settlements ORDER BY settle_date,id').fetchall():
  ents=entries_between(c,base,prev,s['settle_date']);t=cash_totals(c,ents)
  live=round(opening+t['cash_in']-t['cash_out'],2)
  saved=s['closing'] is not None
  p={'id':s['id'],'row':s,'closed':True,'number':s['label_month'],'year':s['label_year'],'label':label_text(s['label_year'],s['label_month']),
     'start':day_after(prev) if prev else base['start_date'],'end':s['settle_date'],'lower':prev or floor,
     'opening':s['opening'] if saved else opening,'cash_in':s['cash_in'] if saved else t['cash_in'],'manager_out':s['manager_out'] if saved else t['manager_out'],
     'custody_out':s['custody_out'] if saved else t['custody_out'],'closing':s['closing'] if saved else live,'live_closing':live,
     'drift':saved and abs(live-s['closing'])>0.005,'entries':ents}
  p['cash_out']=round(p['manager_out']+p['custody_out'],2)
  chain.append(p);opening=p['closing'];prev=s['settle_date']
 ents=entries_between(c,base,prev,None);t=cash_totals(c,ents)
 today=date.today();ny,nm=today.year,today.month
 if chain:
  ly,lm=chain[-1]['year'],chain[-1]['number']
  nxt=(ly+1,1) if lm==12 else (ly,lm+1)
  ny,nm=max((ny,nm),nxt)
 cur={'id':None,'closed':False,'number':nm,'year':ny,'label':label_text(ny,nm),'start':day_after(prev) if prev else base['start_date'],'end':None,'lower':prev or floor,
      'opening':opening,'cash_in':t['cash_in'],'manager_out':t['manager_out'],'custody_out':t['custody_out'],'cash_out':t['cash_out'],
      'closing':round(opening+t['cash_in']-t['cash_out'],2),'live_closing':None,'drift':False,'entries':ents}
 chain.append(cur)
 for p in chain:
  p['staff']=staff_report(c,p['lower'],p['end']);t=p['staff']['totals']
  p['staff_spent']=round((t['approved']+t['pending'])/100,2)                  # employees' real spending (approved + pending, never rejected)
  p['actual_expenses']=round(p['manager_out']+p['staff_spent'],2)             # manager + employees, custody hand-overs not counted twice
  p['staff_remaining']=round(sum(b['remaining'] for b in p['staff']['balances'])/100,2)   # custody still held by employees at period end
 return chain

def validate_new(c,base,chain,day,ly,lm,confirm_pending,must_follow_last=False):
 if not day:return 'تاريخ التسوية غير صالح.'
 if day>date.today().isoformat():return 'لا يمكن تحديد تسوية بتاريخ مستقبلي.'
 if day<base['start_date']:return 'تاريخ التسوية قبل بداية الكشف ('+base['start_date']+').'
 if not 2000<=ly<=2100 or not 1<=lm<=12:return 'شهر التسوية غير صالح.'
 if c.execute('SELECT 1 FROM custody_settlements WHERE settle_date=?',(day,)).fetchone():return 'توجد تسوية مسجلة بنفس التاريخ.'
 if c.execute('SELECT 1 FROM custody_settlements WHERE label_year=? AND label_month=?',(ly,lm)).fetchone():return 'توجد تسوية مسجلة بالفعل باسم '+label_text(ly,lm)+'؛ اختر شهرًا آخر.'
 closed=[p for p in chain if p['closed']]
 last=closed[-1]['end'] if closed else None
 if must_follow_last and last and day<=last:return 'تاريخ التسوية الجديدة يجب أن يكون بعد آخر تسوية ('+last+').'
 prev=c.execute('SELECT MAX(settle_date) d FROM custody_settlements WHERE settle_date<?',(day,)).fetchone()['d']
 pending=staff_report(c,prev or day_before(base['start_date']),day)['totals']['pending_count']
 if pending and not confirm_pending:return f'يوجد {pending} مصروف معلق لموظفين لم تتم مراجعته ضمن هذه الفترة. راجعه أولًا أو أكّد التسوية رغم وجوده.'
 return None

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
 return render_template_string('''<form method="post" action="{{action}}" class="fields" {% if confirm_js %}onsubmit="return confirm('تأكيد تسوية العهدة بالتاريخ المحدد؟')"{% endif %}><input type="hidden" name="csrf" value="{{token}}"><div><label>تاريخ التسوية</label><input type="date" name="settle_date" value="{{day}}" max="{{today}}" required onchange="var d=new Date(this.value);if(!isNaN(d)){document.getElementById('lm').value=d.getMonth()+1;document.getElementById('ly').value=d.getFullYear()}"></div><div><label>تسوية شهر</label><select name="label_month" id="lm">{% for i,n in months %}<option value="{{i}}" {{'selected' if i==cur.number}}>{{n}}</option>{% endfor %}</select></div><div><label>السنة</label><input type="number" name="label_year" id="ly" min="2000" max="2100" value="{{cur.year}}" required></div><div><label>ملاحظة</label><input name="note" maxlength="300"></div><div><label><input type="checkbox" name="confirm_pending" value="1"> تأكيد التسوية رغم وجود مصروفات معلقة للموظفين</label></div><div><button class="btn">{{button}}</button></div></form>''',
  action=action or url_for('settlements.settle'),day=day or today.isoformat(),today=today.isoformat(),cur=cur,token=token(),months=list(enumerate(MONTHS,1)),confirm_js=entry_id is None,button='تسوية العهدة' if entry_id is None else 'اعتماد نقطة التسوية')

def base_form_html(base):
 with db() as c:
  months=c.execute('SELECT id,year,month FROM cash_months ORDER BY year,month').fetchall()
 return render_template_string('''<form method="post" action="{{url_for('settlements.base')}}" class="fields"><input type="hidden" name="csrf" value="{{token}}"><div><label>أول تاريخ في الكشف</label><input type="date" name="start_date" value="{{b.start_date if b else '2026-10-25'}}" required></div><div><label>رصيد أول المدة قبل هذا التاريخ</label><input type="number" step="0.01" name="opening" value="{{b.opening if b else ''}}" required></div><div><label>أقدم شهر كشف يُعتمد عليه</label><select name="first_month_id">{% for m in months %}<option value="{{m.id}}" {{'selected' if b and m.id==b.first_month_id}}>{{m.month}}/{{m.year}}</option>{% endfor %}</select></div><div><button class="btn secondary">حفظ الضبط وإعادة حساب الأرصدة المحفوظة</button></div></form><p class="muted">الحركات المستوردة من كشوف أقدم من الشهر المحدد تبقى في قاعدة البيانات لكنها لا تدخل أي فترة، لأن تواريخها القديمة غير موثوقة.</p>''',b=base,months=months,token=token())

# ---------- pages ----------
@bp.route('/')
def home():
 viewer()
 today=date.today()
 with db() as c:
  chain=build_chain(c);base=base_row(c)
 if not chain:
  return page('كشف فترات التسوية','''<div class="card"><p>لم يُضبط بدء الكشف بعد.</p>{% if can_edit %}{{base_form|safe}}{% else %}<p class="muted">يرجى التواصل مع المدير لإعداد بداية الكشف.</p>{% endif %}</div>''',base_form=base_form_html(None),can_edit='settlements_edit' in set(getattr(g,'section_perms',set())))
 cur=chain[-1]
 can_edit='settlements_edit' in set(getattr(g,'section_perms',set()))
 # page() supplies user_perms as a template context value; pass the effective edit flag explicitly below.
 return page('التسويات','''<div class="card"><div class="actions noprint"><a class="btn" href="{{url_for('settlements.current')}}">الفترة الحالية رقم {{cur.number}}</a>{% if can_cash_edit %}<a class="btn" href="{{url_for('cash.daily_entry',year=today.year,month=today.month)}}">+ إدخال حركة</a>{% endif %}<a class="btn secondary" href="{{url_for('settlements.current_export')}}">تصدير الفترة الحالية Excel</a>{% if can_edit %}<a class="btn secondary" href="{{url_for('settlements.mark')}}">تحديد مصروف تسوية سابقة</a>{% if can_cash_edit %}<a class="btn secondary" href="{{url_for('cash.import_page')}}">استيراد Excel</a>{% endif %}{% endif %}<button class="btn secondary" onclick="window.print()">طباعة</button></div>
 <p class="muted">اختر أي تسوية سابقة أو الفترة الحالية لعرض تفاصيلها. {% if can_edit %}يمكنك إدارة التسويات من أدوات الإدارة أدناه.{% else %}هذا القسم متاح للموظفين للعرض فقط دون أي صلاحيات تعديل.{% endif %}</p>
 <div class="tablewrap"><table><thead><tr><th>الفترة</th><th>الحالة</th><th>من</th><th>إلى</th><th>رصيد أول المدة</th><th>الوارد</th><th>المنصرف من الخزينة</th><th>مصروفات المدير</th><th>مصروفات الموظفين</th><th>إجمالي المصروفات الفعلية</th><th>رصيد آخر المدة</th><th>العهد المسلّمة</th><th>المتبقي لدى الموظفين</th><th></th></tr></thead><tbody>{% for p in chain %}<tr><td><b>{{'تسوية' if p.closed else 'الفترة الحالية'}} رقم {{p.number}}</b><br><small class="muted">{{p.label}}</small></td><td>{{'مغلقة' if p.closed else 'جارية'}}</td><td>{{p.start}}</td><td>{{p.end or 'حتى الآن'}}</td><td>{{money(p.opening)}}</td><td>{{money(p.cash_in)}}</td><td>{{money(p.cash_out)}}</td><td>{{money(p.manager_out)}}</td><td>{{money(p.staff_spent)}}</td><td><b>{{money(p.actual_expenses)}}</b></td><td><b>{{money(p.closing)}}</b></td><td>{{money(p.custody_out)}}</td><td>{{money(p.staff_remaining)}}</td><td><a class="btn secondary" href="{{url_for('settlements.detail',sid=p.id) if p.closed else url_for('settlements.current')}}">عرض</a></td></tr>{% endfor %}</tbody></table></div></div>
 <div class="card"><h2>ملخص الفترة الحالية رقم {{cur.number}}</h2><div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(cur.opening)}}</b></div><div class="stat"><span>الوارد</span><b>{{money(cur.cash_in)}}</b></div><div class="stat"><span>رصيد الخزينة الحالي</span><b class="{{'negative' if cur.closing<0 else ''}}">{{money(cur.closing)}}</b></div><div class="stat"><span>إجمالي المصروفات الفعلية</span><b>{{money(cur.actual_expenses)}}</b></div></div></div>
 <div class="card"><h2>قسم المصروفات — المدير والموظفون (بدون العهدة)</h2><div class="grid"><div class="stat"><span>مصروفات المدير</span><b>{{money(cur.manager_out)}}</b></div><div class="stat"><span>مصروفات الموظفين الفعلية (معتمد + معلق)</span><b>{{money(cur.staff_spent)}}</b></div><div class="stat"><span>إجمالي المصروفات الفعلية</span><b>{{money(cur.actual_expenses)}}</b></div></div><p class="muted">لا تُضاف العهد المسلّمة إلى المصروفات الفعلية مرة ثانية؛ يُحتسب ما أنفقه الموظفون فقط، دون المصروفات المرفوضة.</p></div>
 <div class="card"><h2>قسم العهد — العهد المسلّمة والمتبقي لدى الموظفين</h2><div class="grid"><div class="stat"><span>إجمالي العهد المسلّمة</span><b>{{money(cur.custody_out)}}</b></div><div class="stat"><span>المتبقي لدى الموظفين</span><b>{{money(cur.staff_remaining)}}</b></div></div><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>العهد المسلّمة</th><th>المصروف</th><th>المرتجع</th><th>المتبقي لدى الموظف</th></tr></thead><tbody>{% for b in cur.staff.balances %}<tr><td>{{b.name}}</td><td>{{egp(b.handed)}}</td><td>{{egp(b.spent)}}</td><td>{{egp(b.returned)}}</td><td><b>{{egp(b.remaining)}}</b></td></tr>{% else %}<tr><td colspan="5">لا توجد عهد مسجلة.</td></tr>{% endfor %}</tbody></table></div></div>
 {% if can_edit %}<div class="card noprint"><h2>إدارة التسوية الحالية</h2>{{settle_html|safe}}</div><div class="card noprint"><h2>ضبط بداية الكشف</h2>{{base_form|safe}}</div>{% endif %}''',
  chain=chain,cur=cur,today=today,money=fmoney,egp=egp,months=list(enumerate(MONTHS,1)),settle_html=settle_form_html(cur,today),base_form=base_form_html(base),can_edit=can_edit,can_cash_edit='cash_edit' in set(getattr(g,'section_perms',set())))

@bp.route('/base',methods=['POST'])
def base():
 manager();check_token()
 d=iso(request.form.get('start_date'))
 try:opening=round(float(request.form.get('opening','')),2);first=int(request.form.get('first_month_id',''))
 except ValueError:abort(400)
 with db() as c:
  if not d or not c.execute('SELECT 1 FROM cash_months WHERE id=?',(first,)).fetchone() or abs(opening)>1e12:abort(400)
  c.execute('INSERT OR REPLACE INTO cash_period_base(id,start_date,opening,first_month_id,note) VALUES(1,?,?,?,?)',(d,opening,first,'ضبط يدوي'))
  refresh_snapshots(c);c.commit()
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
  chain=build_chain(c)
  if not chain:abort(400)
  err=validate_new(c,base_row(c),chain,day,ly,lm,request.form.get('confirm_pending')=='1',must_follow_last=True)
  if err:flash(err);return redirect(url_for('settlements.home'))
  c.execute('INSERT INTO custody_settlements(settle_date,cash_entry_id,label_year,label_month,note,created_by) VALUES(?,?,?,?,?,?)',(day,None,ly,lm,request.form.get('note','').strip()[:300],session.get('account','')))
  refresh_snapshots(c,from_date=day);c.commit()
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
 return page('تحديد مصروف التسوية','''<div class="card"><p>اختر المصروف الذي تمت عنده تسوية العهدة. تاريخ هذا المصروف الفعلي هو تاريخ التسوية، وكل ما بعده حتى التسوية التالية يقع تحت التسوية التالية.</p><form method="get" class="fields noprint"><div><label>من تاريخ</label><input type="date" name="from" value="{{d_from}}"></div><div><label>إلى تاريخ</label><input type="date" name="to" value="{{d_to}}"></div><div><label>بحث (بيان / مستفيد / تصنيف)</label><input name="q" value="{{q}}"></div><div><button class="btn">عرض</button> <a class="btn secondary" href="{{url_for('settlements.home')}}">رجوع</a></div></form></div>
 <div class="card"><div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>رقم الإذن</th><th>البيان</th><th>التصنيف</th><th>المستفيد</th><th>المنصرف</th><th></th></tr></thead><tbody>{% for e in entries %}<tr><td>{{e.entry_date}}</td><td>{{e.voucher}}</td><td>{{e.description}}</td><td>{{e.category}}</td><td>{{e.payee}}</td><td>{{money(e.cash_out)}}</td><td>{% if e.id in marked %}<b>نقطة تسوية</b>{% else %}<a class="btn secondary" href="{{url_for('settlements.mark_confirm',entry_id=e.id)}}">اختيار</a>{% endif %}</td></tr>{% else %}<tr><td colspan="7">لا توجد مصروفات في هذه المدة.</td></tr>{% endfor %}</tbody></table></div></div>''',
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
   err=validate_new(c,base,chain,day,ly,lm,request.form.get('confirm_pending')=='1')
   if err:flash(err);return redirect(url_for('settlements.mark_confirm',entry_id=entry_id))
   c.execute('INSERT INTO custody_settlements(settle_date,cash_entry_id,label_year,label_month,note,created_by) VALUES(?,?,?,?,?,?)',(day,entry_id,ly,lm,request.form.get('note','').strip()[:300],session.get('account','')))
   refresh_snapshots(c,from_date=day);c.commit()
   flash('تم تسجيل تسوية العهدة رقم '+str(lm)+' ('+label_text(ly,lm)+') بتاريخ '+day);return redirect(url_for('settlements.home'))
  day=iso(e['entry_date']) or date.today().isoformat()
  prev=c.execute('SELECT MAX(settle_date) d FROM custody_settlements WHERE settle_date<?',(day,)).fetchone()['d']
  ents=entries_between(c,base,prev,day);t=cash_totals(c,ents)
  opening=base['opening'] if not prev else c.execute('SELECT closing FROM custody_settlements WHERE settle_date=?',(prev,)).fetchone()['closing']
 y,m=int(day[:4]),int(day[5:7])
 return page('تأكيد نقطة التسوية','''<div class="card"><h2>المصروف المختار</h2><p>{{e.entry_date}} — {{e.description}} — {{money(e.cash_out)}} {% if e.payee %}— {{e.payee}}{% endif %}</p>{% if e.warning %}<div class="alert">{{e.warning}} — تأكد من التاريخ أدناه.</div>{% endif %}</div>
 <div class="card"><h2>الفترة التي ستُقفل بهذه التسوية</h2><p class="muted">من {{('بعد '+prev) if prev else 'بداية الكشف'}} إلى {{day}} (شاملة)</p><div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(opening)}}</b></div><div class="stat"><span>الوارد</span><b>{{money(t.cash_in)}}</b></div><div class="stat"><span>المنصرف</span><b>{{money(t.cash_out)}}</b></div><div class="stat"><span>رصيد آخر المدة</span><b>{{money(opening+t.cash_in-t.cash_out)}}</b></div></div></div>
 <div class="card">{{form|safe}}<p><a class="btn secondary" href="{{url_for('settlements.mark')}}">رجوع</a></p></div>''',
  e=e,day=day,prev=prev,t=t,opening=opening,money=fmoney,form=settle_form_html({'number':m,'year':y},date.today(),action=url_for('settlements.mark_confirm',entry_id=entry_id),day=day,entry_id=entry_id))

def linked_ids():
 with db() as c:return {r[0] for r in c.execute('SELECT cash_entry_id FROM staff_advances WHERE cash_entry_id IS NOT NULL')}

def render_period(p,export_url):
 title=('تسوية رقم %d — %s' if p['closed'] else 'الفترة الجارية رقم %d — %s')%(p['number'],p['label'])
 balance=p['opening'];rows=[]
 for e in p['entries']:
  balance=round(balance+e['cash_in']-e['cash_out'],2);rows.append((e,balance))
 can_edit='settlements_edit' in set(getattr(g,'section_perms',set()))
 return page(title,'''<div class="card"><h2>{{heading}}</h2><p class="muted">من {{p.start}} إلى {{p.end or 'اليوم (فترة مفتوحة)'}}{% if p.closed %} — مغلقة{% else %} — جارية{% endif %}</p><div class="actions noprint"><a class="btn secondary" href="{{url_for('settlements.home')}}">كل الفترات</a><a class="btn" href="{{export_url}}">تصدير Excel</a>{% if can_cash_edit %}<a class="btn secondary" href="{{url_for('cash.daily_entry',year=today.year,month=today.month)}}">+ إدخال حركة</a>{% endif %}<button class="btn secondary" onclick="window.print()">طباعة</button>{% if p.closed and can_edit %}<form method="post" action="{{url_for('settlements.delete',sid=p.id)}}" style="display:inline" onsubmit="return confirm('حذف نقطة التسوية فقط؟ لا تتغير حركات الخزينة، وتُعاد أرصدة الفترات التالية.')"><input type="hidden" name="csrf" value="{{token}}"><button class="btn secondary">حذف التسوية</button></form>{% endif %}</div></div>
 {% if p.drift %}<div class="alert">تغيّرت حركات الخزينة بعد حفظ هذه التسوية: الرصيد المحفوظ {{money(p.closing)}} والمحسوب الآن {{money(p.live_closing)}}. لم يُعدَّل أي رصيد محفوظ.</div>{% endif %}
 <div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(p.opening)}}</b></div><div class="stat"><span>إجمالي الوارد</span><b>{{money(p.cash_in)}}</b></div><div class="stat"><span>إجمالي المنصرف</span><b>{{money(p.cash_out)}}</b></div><div class="stat"><span>رصيد آخر المدة</span><b class="{{'negative' if p.closing<0 else ''}}">{{money(p.closing)}}</b></div></div>
 <div class="card"><h2>قسم المصروفات — المدير والموظفون (بدون العهدة)</h2><div class="grid"><div class="stat"><span>مصروفات المدير</span><b>{{money(p.manager_out)}}</b></div><div class="stat"><span>مصروفات الموظفين الفعلية (معتمد + معلق)</span><b>{{money(p.staff_spent)}}</b></div><div class="stat"><span>إجمالي المصروفات الفعلية</span><b>{{money(p.actual_expenses)}}</b></div></div></div><div class="card"><h2>قسم العهد — العهد المسلّمة والمتبقي لدى الموظفين</h2><div class="grid"><div class="stat"><span>العهد المسلّمة</span><b>{{money(p.custody_out)}}</b></div><div class="stat"><span>المتبقي لدى الموظفين</span><b>{{money(p.staff_remaining)}}</b></div></div></div>
 <div class="card"><h2>حركات الفترة ({{rows|length}})</h2><div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>رقم الإذن</th><th>البيان</th><th>البند</th><th>المستلم</th><th>الجهة</th><th>وارد</th><th>منصرف</th><th>الرصيد</th><th class="noprint"></th></tr></thead><tbody><tr><td colspan="8">رصيد أول المدة</td><td>{{money(p.opening)}}</td><td class="noprint"></td></tr>{% for e,b in rows %}<tr><td>{{e.entry_date}}</td><td>{{e.voucher}}</td><td>{{e.description}}</td><td>{{e.category}}</td><td>{{e.payee or '—'}}</td><td>{{'موظف (عهدة)' if (e.id in linked or e.category=='عهدة') else ('—' if not e.cash_out else 'المدير')}}</td><td>{{money(e.cash_in) if e.cash_in else '—'}}</td><td>{{money(e.cash_out) if e.cash_out else '—'}}</td><td class="{{'negative' if b<0 else ''}}">{{money(b)}}</td><td class="noprint">{% if can_cash_edit %}<a href="{{url_for('cash.detail_page',entry_id=e.id)}}">تفاصيل</a> · <a href="{{url_for('cash.edit_page',entry_id=e.id)}}">تعديل</a>{% else %}عرض فقط{% endif %}</td></tr>{% else %}<tr><td colspan="10">لا توجد حركات في هذه الفترة.</td></tr>{% endfor %}</tbody></table></div></div>
 <div class="card"><h2>مصروفات الموظفين الفعلية (منفصلة عن مصروفات المدير)</h2><div class="grid"><div class="stat"><span>معتمد</span><b>{{egp(s.totals.approved)}}</b></div><div class="stat"><span>معلق</span><b>{{egp(s.totals.pending)}}</b></div><div class="stat"><span>مرفوض</span><b>{{egp(s.totals.rejected)}}</b></div><div class="stat"><span>مرتجع</span><b>{{egp(s.totals.returned)}}</b></div></div><div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>الموظف</th><th>المستفيد</th><th>البند</th><th>البيان</th><th>المبلغ</th><th>الحالة</th></tr></thead><tbody>{% for x in s.spending_grouped %}<tr><td>{{x.spend_date}}</td><td>{{x.employee}}</td><td>{{x.payee}}</td><td>{{x.category}}</td><td>{{x.description}}</td><td>{{egp(x.amount_cents)}}{% if x.parts|length>1 %}<br><small class="muted">{% for p in x.parts %}{{egp(p)}}{% if not loop.last %} + {% endif %}{% endfor %}</small>{% endif %}</td><td>{{status[x.status]}}</td></tr>{% else %}<tr><td colspan="7">لا توجد.</td></tr>{% endfor %}</tbody></table></div></div>
 <div class="card"><h2>رصيد العهدة لكل موظف حتى نهاية الفترة</h2><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>المسلّم</th><th>المصروف</th><th>المرتجع</th><th>المتبقي</th></tr></thead><tbody>{% for b in s.balances %}<tr><td>{{b.name}}</td><td>{{egp(b.handed)}}</td><td>{{egp(b.spent)}}</td><td>{{egp(b.returned)}}</td><td><b>{{egp(b.remaining)}}</b></td></tr>{% else %}<tr><td colspan="5">لا توجد عهد.</td></tr>{% endfor %}</tbody></table></div></div>
 {% if not p.closed and can_edit %}<div class="card noprint"><h2>تسوية العهدة</h2>{{settle_html|safe}}</div>{% endif %}''',
  p=p,heading=title,rows=rows,s=p['staff'],export_url=export_url,today=date.today(),money=fmoney,egp=egp,status=STATUS,token=token(),
  linked=linked_ids(),settle_html=settle_form_html(p,date.today()) if not p['closed'] else '',can_edit=can_edit,can_cash_edit='cash_edit' in set(getattr(g,'section_perms',set())))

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

@bp.route('/<int:sid>/delete',methods=['POST'])
def delete(sid):
 manager();check_token()
 with db() as c:
  row=c.execute('SELECT settle_date FROM custody_settlements WHERE id=?',(sid,)).fetchone()
  if not row:abort(404)
  c.execute('DELETE FROM custody_settlements WHERE id=?',(sid,))
  refresh_snapshots(c,from_date=row['settle_date']);c.commit()
 flash('تم حذف نقطة التسوية فقط؛ لم تتغير حركات الخزينة، وأُعيد ترحيل أرصدة الفترات التالية.');return redirect(url_for('settlements.home'))
