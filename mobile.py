"""SMART mobile mini version  (/m/).

Three compact phone dashboards that reuse the same accounts, permissions and data as the full program:
  /m/treasury  Treasury dashboard: current settlement period, its expenses, and custody (العهد)
  /m/mills     Mills analytics dashboard for Luxor
  /m/ops       Merchant operations dashboard for the Luxor branch

Nothing here writes to the database.  Access follows the central guard in unified_server (sections.py).
"""
import calendar,re,sqlite3
from datetime import date
from flask import Blueprint,request,session,redirect,url_for,abort,render_template_string,jsonify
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

SHELL_HEAD='''<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0b6b8a"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes"><link rel="manifest" href="{{url_for('mobile.manifest')}}"><link rel="apple-touch-icon" href="{{url_for('logo_file')}}"><title>{{title}} | SMART</title><style>
:root{--bg:#f3f6f9;--card:#fff;--ink:#12202b;--mut:#64748b;--brand:#0b6b8a;--ok:#0f9d58;--bad:#d93025;--line:#e2e8f0;--warn:#b7791f}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Tahoma,Arial,sans-serif;padding-bottom:calc(68px + env(safe-area-inset-bottom))}
header{position:sticky;top:0;z-index:5;background:var(--brand);color:#fff;padding:calc(10px + env(safe-area-inset-top)) 14px 10px;display:flex;align-items:center;gap:10px}
header h1{font-size:17px;margin:0;flex:1}header a,header button{color:#fff;background:rgba(255,255,255,.18);border:0;border-radius:10px;padding:6px 10px;font:inherit;text-decoration:none}
main{padding:12px;max-width:640px;margin:0 auto}.sub{color:var(--mut);font-size:13px;margin:0 2px 10px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.card{background:var(--card);border-radius:14px;padding:12px;box-shadow:0 1px 3px rgba(15,23,42,.08);margin-bottom:12px}
.kpi{background:var(--card);border-radius:14px;padding:11px 12px;box-shadow:0 1px 3px rgba(15,23,42,.08)}.kpi span{display:block;color:var(--mut);font-size:12px}.kpi b{display:block;font-size:19px;margin-top:2px;font-variant-numeric:tabular-nums}
.kpi.main b{color:var(--brand)}.neg{color:var(--bad)!important}.pos{color:var(--ok)}h2{font-size:15px;margin:2px 0 8px}
.row{display:flex;justify-content:space-between;gap:10px;padding:9px 0;border-top:1px solid var(--line)}.row:first-of-type{border-top:0}.row .t{flex:1;min-width:0}.row .t b{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.row .t small{color:var(--mut)}.row .v{font-weight:700;white-space:nowrap;font-variant-numeric:tabular-nums}
.tag{display:inline-block;border-radius:8px;padding:0 7px;font-size:11px;background:#e6f2f6;color:var(--brand);margin-inline-start:4px}.tag.c{background:#fff4d6;color:var(--warn)}
.bar{height:10px;border-radius:6px;background:#e5eaf0;overflow:hidden;display:flex}.bar i{display:block;height:100%}.bar .a{background:var(--brand)}.bar .b{background:#f2b33d}
.legend{display:flex;gap:14px;font-size:12px;color:var(--mut);margin-top:6px}.legend em{font-style:normal;display:inline-block;width:10px;height:10px;border-radius:3px;margin-inline-end:4px}
.chart{display:flex;align-items:flex-end;gap:4px;height:92px;padding-top:6px}.chart div{flex:1;background:var(--brand);border-radius:4px 4px 0 0;min-height:2px;opacity:.85}.chart div.last{background:var(--ok);opacity:1}
.axis{display:flex;gap:4px;font-size:10px;color:var(--mut)}.axis span{flex:1;text-align:center;overflow:hidden}
.chips{display:flex;gap:8px;overflow-x:auto;padding-bottom:6px;margin-bottom:8px}.chips a{white-space:nowrap;border:1px solid var(--line);background:#fff;border-radius:18px;padding:5px 12px;color:var(--ink);text-decoration:none;font-size:13px}.chips a.on{background:var(--brand);color:#fff;border-color:var(--brand)}
.big{display:flex;align-items:center;gap:12px;background:var(--card);border-radius:16px;padding:16px;margin-bottom:12px;text-decoration:none;color:var(--ink);box-shadow:0 1px 3px rgba(15,23,42,.08)}.big i{font-style:normal;font-size:30px}.big b{display:block;font-size:17px}.big small{color:var(--mut)}
.more{display:block;text-align:center;padding:10px;color:var(--brand);text-decoration:none}.empty{color:var(--mut);text-align:center;padding:14px 0}.warn{background:#fff4d6;color:#7a5a00;border-radius:12px;padding:10px 12px;margin-bottom:12px;font-size:13px}
nav.tabs{position:fixed;inset:auto 0 0 0;background:#fff;border-top:1px solid var(--line);display:flex;padding-bottom:env(safe-area-inset-bottom);z-index:6}nav.tabs a{flex:1;text-align:center;padding:8px 2px 7px;text-decoration:none;color:var(--mut);font-size:11px}nav.tabs a i{display:block;font-style:normal;font-size:20px}nav.tabs a.on{color:var(--brand);font-weight:700}
.foot{text-align:center;color:var(--mut);font-size:12px;margin:14px 0}.foot form{display:inline}.foot button,.foot a{background:none;border:0;color:var(--brand);font:inherit;text-decoration:underline;padding:0 6px}
</style></head><body><header><h1>{{title}}</h1><a href="{{request.full_path}}" aria-label="تحديث">⟳</a></header><main>'''
SHELL_TAIL='''<div class="foot">{{user}} · <a href="/">النسخة الكاملة</a> · <form method="post" action="/logout"><button>خروج</button></form><br>آخر تحديث {{now}}</div></main>{% if tabs|length>1 %}<nav class="tabs">{% for k,l,i in tabs %}<a class="{{'on' if k==active}}" href="{{url_for('mobile.'+k)}}"><i>{{i}}</i>{{l}}</a>{% endfor %}</nav>{% endif %}<script>setTimeout(function(){location.reload()},300000)</script></body></html>'''

def render(title,active,body,**ctx):
 tabs,role,perms=allowed_tabs()
 from datetime import datetime
 return render_template_string(SHELL_HEAD+body+SHELL_TAIL,title=title,active=active,tabs=tabs,user=session.get('account',''),now=datetime.now().strftime('%H:%M'),egp=egp,money=money,num=num,ds=ds,**ctx)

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
 return render('SMART','home','''<p class="sub">اختر اللوحة</p>{% for k,l,i in tabs %}<a class="big" href="{{url_for('mobile.'+k)}}"><i>{{i}}</i><span><b>{{ {'treasury':'لوحة الخزينة','mills':'لوحة مطاحن الأقصر','ops':'لوحة عمليات فرع الأقصر'}[k] }}</b><small>{{ {'treasury':'التسوية الحالية والمصروفات والعهد','mills':'العمليات والمبيعات والتنبيهات','ops':'التجار والعمليات والمبالغ'}[k] }}</small></span></a>{% endfor %}''')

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
  return render('الخزينة','treasury','<div class="card empty">لم يُضبط كشف الخزينة بعد. افتح النسخة الكاملة لضبط بداية الكشف.</div>')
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
 body='''<p class="sub">الفترة الجارية رقم {{cur.number}} · من {{ds(cur.start)}} حتى اليوم</p>
<div class="grid"><div class="kpi"><span>رصيد أول المدة</span><b>{{money(cur.opening)}}</b></div><div class="kpi"><span>الوارد</span><b class="pos">{{money(cur.cash_in)}}</b></div><div class="kpi"><span>المنصرف</span><b>{{money(cur.cash_out)}}</b></div><div class="kpi main"><span>الرصيد الحالي</span><b class="{{'neg' if cur.closing<0}}">{{money(cur.closing)}}</b></div></div>
<div class="grid" style="margin-top:12px"><div class="kpi"><span>مصروفات المدير</span><b>{{money(cur.manager_out)}}</b></div><div class="kpi"><span>مصروفات الموظفين</span><b>{{money(cur.staff_spent)}}</b></div><div class="kpi main"><span>إجمالي المصروفات الفعلية</span><b>{{money(cur.actual_expenses)}}</b></div><div class="kpi"><span>المتبقي لدى الموظفين</span><b>{{money(cur.staff_remaining)}}</b></div></div>
<div class="card" style="margin-top:12px"><h2>تفصيل المنصرف</h2><div class="bar"><i class="a" style="width:{{split.manager}}%"></i><i class="b" style="width:{{split.custody}}%"></i></div><div class="legend"><span><em style="background:var(--brand)"></em>مصروفات المدير {{money(cur.manager_out)}}</span><span><em style="background:#f2b33d"></em>عهد الموظفين {{money(cur.custody_out)}}</span></div></div>
<div class="card"><h2>مصروفات التسوية الحالية ({{expenses|length}})</h2>{% for e in (expenses if show_all else expenses[:15]) %}<div class="row"><div class="t"><b>{{e.description}}</b><small>{{ds(e.entry_date)}}{% if e.category %} · {{e.category}}{% endif %}{% if e.payee %} · {{e.payee}}{% endif %}</small></div><div class="v">{{money(e.cash_out)}}<br>{% if e.id in linked or e.category=='عهدة' %}<span class="tag c">عهدة</span>{% else %}<span class="tag">المدير</span>{% endif %}</div></div>{% else %}<div class="empty">لا مصروفات بعد في هذه الفترة</div>{% endfor %}{% if expenses|length>15 and not show_all %}<a class="more" href="?all=1">عرض كل المصروفات ({{expenses|length}})</a>{% endif %}</div>
{% if top_cats %}<div class="card"><h2>أعلى البنود إنفاقًا</h2>{% for n,v in top_cats %}<div class="row"><div class="t"><b>{{n}}</b></div><div class="v">{{money(v)}}</div></div>{% endfor %}</div>{% endif %}
{% if custody_ok %}<div class="card"><h2>العهد</h2><div class="grid"><div class="kpi"><span>عهد مسلمة بالفترة</span><b>{{egp(staff.totals.handed)}}</b></div><div class="kpi"><span>مصروف معتمد</span><b>{{egp(staff.totals.approved)}}</b></div><div class="kpi"><span>معلق للاعتماد</span><b class="{{'neg' if staff.totals.pending_ops}}">{{egp(staff.totals.pending)}} ({{staff.totals.pending_ops}})</b></div><div class="kpi"><span>مرتجع</span><b>{{egp(staff.totals.returned)}}</b></div></div>
<h2 style="margin-top:12px">رصيد العهدة لدى الموظفين</h2>{% for b in balances %}<div class="row"><div class="t"><b>{{b.name}}</b><small>مسلّم {{egp(b.handed)}} · مصروف {{egp(b.spent)}}{% if b.returned %} · مرتجع {{egp(b.returned)}}{% endif %}</small></div><div class="v {{'neg' if b.remaining<0}}">{{egp(b.remaining)}}</div></div>{% else %}<div class="empty">لا عهد</div>{% endfor %}
{% if pending %}<h2 style="margin-top:12px">مصروفات بانتظار الاعتماد</h2>{% for x in pending %}<div class="row"><div class="t"><b>{{x.description}}</b><small>{{x.employee}} · {{ds(x.spend_date)}}</small></div><div class="v">{{egp(x.amount_cents)}}</div></div>{% endfor %}{% endif %}</div>{% endif %}
{% if last %}<div class="card"><h2>آخر تسوية مغلقة</h2><div class="row"><div class="t"><b>التسوية رقم {{last.number}}</b><small>حتى {{ds(last.end)}}</small></div><div class="v">{{money(last.closing)}}</div></div></div>{% endif %}'''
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
 body='''<div class="chips"><a href="?month={{prev}}">‹ {{ds(prev)}}</a><a class="on" href="?month={{month}}">{{ds(month)}}</a><a href="?month={{nxt}}">{{ds(nxt)}} ›</a></div><p class="sub">محافظة الأقصر · من {{ds(start)}} إلى {{ds(end)}}</p>
<div class="grid"><div class="kpi main"><span>المبيعات (ناجحة)</span><b>{{egp(tot.amount)}}</b></div><div class="kpi"><span>عدد العمليات الناجحة</span><b>{{num(tot.n)}}</b></div><div class="kpi"><span>مطاحن نشطة</span><b>{{tot.mills}} / {{total_mills}}</b></div><div class="kpi"><span>تنبيهات التكرار</span><b class="{{'neg' if alerts.n}}">{{num(alerts.n)}}</b></div></div>
<div class="card" style="margin-top:12px"><h2>آخر يوم مسجّل {% if last %}({{ds(last)}}){% endif %}</h2><div class="grid"><div class="kpi"><span>العمليات</span><b>{{num(tod.n)}}</b></div><div class="kpi"><span>المبيعات</span><b>{{egp(tod.amount)}}</b></div></div></div>
<div class="card"><h2>العمليات اليومية</h2>{% if daily %}<div class="chart">{% for d in daily %}<div class="{{'last' if loop.last}}" style="height:{{(100*d.n/mx)|round|int}}%" title="{{d.day}}: {{d.n}}"></div>{% endfor %}</div><div class="axis">{% for d in daily %}<span>{{d.day[8:]}}</span>{% endfor %}</div>{% else %}<div class="empty">لا بيانات لهذا الشهر</div>{% endif %}</div>
<div class="card"><h2>أعلى المطاحن مبيعًا</h2>{% for t in top %}<div class="row"><div class="t"><b>{{t.name}}</b><small>{{num(t.n)}} عملية</small></div><div class="v">{{egp(t.cents)}}</div></div>{% else %}<div class="empty">لا بيانات</div>{% endfor %}</div>
<div class="card"><h2>مقارنة نفس الفترة (من 1 إلى {{end[8:]|int}})</h2>{% for r in cmp %}<div class="row"><div class="t"><b>{{ds(r.month)}}{% if loop.first %} · الحالي{% endif %}</b><small>{{num(r.n)}} عملية · {{num(r.cards)}} بطاقة{% if r.pct is not none %} · <span class="{{'pos' if r.pct>=0 else 'neg'}}">{{'%+.1f'|format(r.pct)}}%</span>{% endif %}</small></div><div class="v">{{egp(r.cents)}}</div></div>{% endfor %}</div>{% if status %}<div class="card"><h2>حالات العمليات</h2>{% for s in status %}<div class="row"><div class="t"><b>{{s.name}}</b></div><div class="v">{{num(s.n)}}</div></div>{% endfor %}</div>{% endif %}'''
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
 body='''<p class="sub">فرع الأقصر · نظام التجار والعمليات</p><div class="chips"><a class="{{'on' if not month}}" href="?">الكل</a>{% for m in months %}<a class="{{'on' if m==month}}" href="?month={{m}}">{{ds(m)}}</a>{% endfor %}</div>
<div class="grid"><div class="kpi main"><span>إجمالي المبالغ</span><b>{{money(k.amount)}}</b></div><div class="kpi"><span>عدد العمليات</span><b>{{num(k.tx)}}</b></div><div class="kpi"><span>تجار نشطون (لهم عمليات)</span><b>{{num(k.active)}}</b></div><div class="kpi"><span>التجار المسجلون</span><b>{{num(k.merchants)}}</b></div></div>
<div class="card" style="margin-top:12px"><h2>حالة الطلبات</h2><div class="row"><div class="t"><b>تم الرد عليهم</b><small>CICO {{k.resp_cico}} · PSP {{k.resp_psp}}</small></div><div class="v pos">{{num(k.responded)}}</div></div><div class="row"><div class="t"><b>بانتظار الرد</b></div><div class="v {{'neg' if k.pending}}">{{num(k.pending)}}</div></div><div class="row"><div class="t"><b>طلبات مرفوضة</b></div><div class="v">{{num(k.rejected)}}</div></div><div class="row"><div class="t"><b>إجمالي الطلبات المقدمة</b></div><div class="v">{{num(k.requested)}}</div></div></div>
<div class="card"><h2>العمليات اليومية</h2>{% if daily %}<div class="chart">{% for d in daily %}<div class="{{'last' if loop.last}}" style="height:{{(100*d.c/mx)|round|int}}%" title="{{d.d}}: {{d.c}}"></div>{% endfor %}</div><div class="axis">{% for d in daily %}<span>{{d.d[8:]}}</span>{% endfor %}</div>{% else %}<div class="empty">لا عمليات في هذه المدة</div>{% endif %}</div>
<div class="card"><h2>حسب النوع</h2>{% for r in bytype %}<div class="row"><div class="t"><b>{{r.op_type}} · {{r.service_type}}</b><small>{{num(r.c)}} عملية</small></div><div class="v">{{money(r.s)}}</div></div>{% else %}<div class="empty">لا بيانات</div>{% endfor %}</div>
<div class="card"><h2>أعلى التجار عمليات</h2>{% for t in top %}<div class="row"><div class="t"><b>{{t.name_ar or t.name_en}}</b><small>{{num(t.c)}} عملية</small></div><div class="v">{{money(t.s)}}</div></div>{% else %}<div class="empty">لا بيانات</div>{% endfor %}</div>'''
 return render('عمليات الأقصر','ops',body,month=month,months=months,k=k,bytype=bytype,daily=daily,mx=mx,top=top)
