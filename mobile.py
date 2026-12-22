"""SMART mobile mini version  (/m/).

Three compact phone dashboards that reuse the same accounts, permissions and data as the full program:
  /m/treasury  Treasury dashboard: current settlement period, its expenses, and custody (العهد)
  /m/mills     Mills analytics dashboard for Luxor
  /m/ops       Merchant operations dashboard for the Luxor branch

Nothing here writes to the database.  Access follows the central guard in unified_server (sections.py).
"""
import calendar,re,sqlite3
from datetime import date
from flask import Blueprint,request,session,redirect,url_for,abort,render_template,jsonify
from markupsafe import Markup,escape

bp=Blueprint('mobile',__name__,url_prefix='/m')
LUXOR='الأقصر'
CTX={}   # filled by setup(): mills module, settlements module, database path, permission function

def setup(mills_module,settlements_module,db_path,perms_fn):
 CTX.update(mills=mills_module,settle=settlements_module,db=str(db_path),perms=perms_fn)

def ds(v):
 return Markup('<bdi dir="ltr">%s</bdi>'%escape(v if v is not None else ''))

def egp(cents):return f'{(cents or 0)/100:,.2f}'
def money(v):return f'{float(v or 0):,.2f}'
def num(v):return f'{int(v or 0):,}'

TABS=(('treasury','الخزينة','🏦'),('mills','مطاحن الأقصر','🌾'),('ops','عمليات الأقصر','🧾'))

def tabs_for(role,perms):
 """Tabs this account may open (same rules as the full program)."""
 out=[]
 if role=='manager':return [t for t in TABS]
 if 'cash_view' in perms:out.append('treasury')
 if ('staff_mills' in perms) if role=='staff' else ('mills_view' in perms):out.append('mills')
 if 'merchants_view' in perms:out.append('ops')
 return [t for t in TABS if t[0] in out]

def allowed_tabs():
 role=session.get('role');perms=CTX['perms']()
 return tabs_for(role,perms),role,perms




def render(title,active,template,**ctx):
 tabs,role,perms=allowed_tabs()
 from datetime import datetime
 return render_template(template,title=title,active=active,tabs=tabs,user=session.get('account',''),now=datetime.now().strftime('%H:%M'),egp=egp,money=money,num=num,ds=ds,**ctx)

def need(tab):
 tabs,role,perms=allowed_tabs()
 if tab not in [t[0] for t in tabs]:abort(403)
 return role,perms

def dbc():
 c=sqlite3.connect(CTX['db'],timeout=15);c.row_factory=sqlite3.Row;return c

# ---------------------------------------------------------------- pages
@bp.route('/')
def home():
 tabs,role,perms=allowed_tabs()
 if len(tabs)==1:return redirect(url_for('mobile.'+tabs[0][0]))
 if not tabs:abort(403)
 return render('SMART','home','mobile/home.html')

@bp.route('/manifest.webmanifest')
def manifest():
 r=jsonify({'name':'SMART — نسخة الموبايل','short_name':'SMART','start_url':'/m/','scope':'/m/','display':'standalone','dir':'rtl','lang':'ar','background_color':'#f3f6f9','theme_color':'#0b6b8a','icons':[{'src':url_for('logo_file'),'sizes':'192x192','type':'image/png'}]})
 r.headers['Content-Type']='application/manifest+json';return r

@bp.route('/treasury')
def treasury():
 role,perms=need('treasury')
 settle=CTX['settle'];show_all=request.args.get('all')=='1'
 with settle.db() as c:
  chain=settle.build_chain(c)
 if not chain:
  return render('الخزينة','treasury','mobile/treasury_empty.html')
 cur=chain[-1];closed=[p for p in chain if p['closed']]
 expenses=[e for e in reversed(cur['entries']) if e['cash_out']>0]
 total_out=cur['cash_out'] or 0
 split={'manager':round(100*cur['manager_out']/total_out) if total_out else 0}
 split['custody']=100-split['manager'] if total_out else 0
 cats={}
 for e in expenses:cats[e['category'] or 'غير مصنف']=cats.get(e['category'] or 'غير مصنف',0)+e['cash_out']
 top_cats=sorted(cats.items(),key=lambda kv:-kv[1])[:5]
 linked=settle.linked_ids()
 staff=cur['staff']
 custody_ok=(role=='manager') or ('allowances_view' in perms)
 balances=[b for b in staff['balances'] if b['remaining'] or b['handed']]
 pending=[x for x in staff['spending_grouped'] if x['status']=='pending'][:5]
 last=closed[-1] if closed else None
 body='mobile/treasury.html'
 return render('الخزينة','treasury',body,cur=cur,expenses=expenses,show_all=show_all,split=split,top_cats=top_cats,linked=linked,staff=staff,custody_ok=custody_ok,balances=balances,pending=pending,last=last)

def month_nav(month):
 y,m=map(int,month.split('-'))
 prev=f'{y-1}-12' if m==1 else f'{y}-{m-1:02d}';nxt=f'{y+1}-01' if m==12 else f'{y}-{m+1:02d}'
 return prev,nxt

def pick_month():
 m=request.args.get('month','')
 return m if re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',m) else date.today().strftime('%Y-%m')

@bp.route('/mills')
def mills():
 need('mills');M=CTX['mills'];month=pick_month()
 y,mo=map(int,month.split('-'));start=f'{month}-01';cal_end=f'{month}-{calendar.monthrange(y,mo)[1]:02d}';today=date.today().isoformat()
 with M.conn() as c:
  last=c.execute('SELECT MAX(t.transaction_day) FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id WHERE t.transaction_day>=? AND t.transaction_day<=? AND m.region=?',(start,min(cal_end,today),LUXOR)).fetchone()[0]
  end=last or min(cal_end,today)
  base=' FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id WHERE t.transaction_day BETWEEN ? AND ? AND m.region=?'
  a=[start,end,LUXOR]
  tot=c.execute('SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) amount,COUNT(DISTINCT t.terminal_id) mills'+base+" AND t.transaction_status='Success'",a).fetchone()
  tod=c.execute('SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) amount,COUNT(DISTINCT t.terminal_id) mills'+base+" AND t.transaction_status='Success' AND t.transaction_day=?",a+[last]).fetchone() if last else {'n':0,'amount':0,'mills':0}
  row=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone();window=row[0] if row else 'day'
  alerts=c.execute('SELECT COUNT(*) AS n,COALESCE(SUM(copies-1),0) extra FROM ('+M.duplicate_sql(window,LUXOR,start,end)+')',(LUXOR,)).fetchone()
  daily=[dict(r) for r in c.execute('SELECT t.transaction_day day,COUNT(*) n,COALESCE(SUM(t.amount_cents),0) cents'+base+" AND t.transaction_status='Success' GROUP BY t.transaction_day ORDER BY t.transaction_day DESC LIMIT 14",a)][::-1]
  top=[dict(r) for r in c.execute('SELECT m.mill_name name,COUNT(*) n,SUM(t.amount_cents) cents'+base+" AND t.transaction_status='Success' GROUP BY t.terminal_id ORDER BY SUM(t.amount_cents) DESC LIMIT 5",a)]
  status=[dict(r) for r in c.execute('SELECT t.transaction_status name,COUNT(*) n'+base+' GROUP BY t.transaction_status ORDER BY n DESC',a)]
  total_mills=c.execute('SELECT COUNT(*) FROM mills_profile WHERE region=?',(LUXOR,)).fetchone()[0]
  cmp_rows=M.month_comparison(c,LUXOR,start,end,4)
 prev,nxt=month_nav(month);mx=max([d['n'] for d in daily] or [1])
 body='mobile/mills.html'
 return render('مطاحن الأقصر','mills',body,month=month,prev=prev,nxt=nxt,start=start,end=end,last=last,tot=tot,tod=tod,alerts=alerts,daily=daily,mx=mx,top=top,status=status,total_mills=total_mills,cmp=cmp_rows)

@bp.route('/ops')
def ops():
 need('ops')
 month=request.args.get('month','');month=month if re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',month) else ''
 db=dbc()
 try:
  q1=lambda sql,a=():db.execute(sql,a).fetchone()[0]
  months=[r[0] for r in db.execute("SELECT DISTINCT substr(local_date,1,7) m FROM mch_transactions WHERE gov=? AND local_date<>'' ORDER BY m DESC LIMIT 6",(LUXOR,))]
  mg=' AND governorate=?';ma=[LUXOR]
  k={'merchants':q1('SELECT COUNT(*) FROM mch_merchants WHERE 1=1'+mg,ma),'requested':q1('SELECT COUNT(*) FROM mch_merchants WHERE has_request=1'+mg,ma)}
  sub='(SELECT id FROM mch_merchants WHERE 1=1'+mg+')'
  k['responded']=q1('SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE merchant_id IN '+sub,ma)
  k['resp_cico']=q1("SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE key_type='CICO' AND merchant_id IN "+sub,ma)
  k['resp_psp']=q1("SELECT COUNT(DISTINCT merchant_id) FROM mch_merchant_keys WHERE key_type='PSP' AND merchant_id IN "+sub,ma)
  k['pending']=q1('SELECT COUNT(*) FROM mch_merchants WHERE has_request=1 AND rejected=0 AND id NOT IN (SELECT merchant_id FROM mch_merchant_keys WHERE merchant_id IS NOT NULL)'+mg,ma)
  k['rejected']=q1('SELECT COUNT(*) FROM mch_merchants WHERE rejected=1'+mg,ma)
  w=' WHERE t.gov=?';a=[LUXOR]
  if month:w+=' AND substr(t.local_date,1,7)=?';a.append(month)
  k['tx']=q1('SELECT COUNT(*) FROM mch_transactions t'+w,a)
  k['amount']=q1('SELECT COALESCE(SUM(amount),0) FROM mch_transactions t'+w,a)
  k['active']=q1('SELECT COUNT(DISTINCT merchant_id) FROM mch_transactions t'+w+' AND t.merchant_id IS NOT NULL',a)
  bytype=[dict(r) for r in db.execute('SELECT op_type,service_type,COUNT(*) c,COALESCE(SUM(amount),0) s FROM mch_transactions t'+w+' GROUP BY op_type,service_type ORDER BY op_type,service_type',a)]
  daily=[dict(r) for r in db.execute("SELECT local_date d,COUNT(*) c,COALESCE(SUM(amount),0) s FROM mch_transactions t"+w+" AND local_date<>'' GROUP BY local_date ORDER BY local_date DESC LIMIT 14",a)][::-1]
  top=[dict(r) for r in db.execute('SELECT m.name_ar,m.name_en,COUNT(*) c,SUM(t.amount) s FROM mch_transactions t JOIN mch_merchants m ON m.id=t.merchant_id'+w+' GROUP BY m.id ORDER BY c DESC LIMIT 5',a)]
 finally:
  db.close()
 mx=max([d['c'] for d in daily] or [1])
 body='mobile/ops.html'
 return render('عمليات الأقصر','ops',body,month=month,months=months,k=k,bytype=bytype,daily=daily,mx=mx,top=top)
