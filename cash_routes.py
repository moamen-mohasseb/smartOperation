"""Petty cash ledger module for the SMART employee app."""
import csv, io, json, os, sqlite3, shutil, tempfile, calendar, hashlib
from datetime import date, datetime
from flask import session
from acl import manager_like
from collections import defaultdict
from flask import Blueprint, request, redirect, url_for, flash, abort, Response, send_file, render_template_string
from werkzeug.utils import secure_filename
from cash_import import parse_month, parse_details, COLS

bp=Blueprint('cash',__name__,url_prefix='/cash')
DB=None;BASE=None;page=None
MONTHS=['يناير','فبراير','مارس','أبريل','مايو','يونيو','يوليو','أغسطس','سبتمبر','أكتوبر','نوفمبر','ديسمبر']
CATS=list(dict.fromkeys(COLS.values()))+['وارد نقدي','مصروفات أخرى','رواتب','اتصالات وإنترنت','إيجار','صيانة','عهدة','أخرى']

def cdb():
    c=sqlite3.connect(DB);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');return c

def fmoney(x):return f'{float(x or 0):,.2f}'
def s(v):return str(v or '')

def setup(database,base,page_function):
    global DB,BASE,page
    DB=database;BASE=base;page=page_function
    with cdb() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS cash_months(
          id INTEGER PRIMARY KEY, year INTEGER NOT NULL, month INTEGER NOT NULL,
          opening REAL NOT NULL DEFAULT 0, opening_manual INTEGER NOT NULL DEFAULT 0,
          source_closing REAL, source_file TEXT, source_hash TEXT,
          note TEXT NOT NULL DEFAULT '', UNIQUE(year,month));
        CREATE TABLE IF NOT EXISTS cash_entries(
          id INTEGER PRIMARY KEY, month_id INTEGER NOT NULL REFERENCES cash_months(id) ON DELETE CASCADE,
          entry_date TEXT NOT NULL, raw_date TEXT NOT NULL DEFAULT '', date_quality TEXT NOT NULL DEFAULT 'exact',
          voucher TEXT NOT NULL DEFAULT '', description TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'مصروفات أخرى',
          cash_in REAL NOT NULL DEFAULT 0 CHECK(cash_in>=0), cash_out REAL NOT NULL DEFAULT 0 CHECK(cash_out>=0),
          category_details TEXT NOT NULL DEFAULT '[]', other_details TEXT NOT NULL DEFAULT '',
          source_balance TEXT NOT NULL DEFAULT '', source_row INTEGER,
          warning TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS cash_audit(id INTEGER PRIMARY KEY, changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, action TEXT NOT NULL, record_id INTEGER, old_value TEXT, new_value TEXT);
        CREATE INDEX IF NOT EXISTS idx_cash_entries_month ON cash_entries(month_id,id);
        CREATE INDEX IF NOT EXISTS idx_cash_entries_date ON cash_entries(entry_date);
        CREATE TABLE IF NOT EXISTS cash_imports(id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE,
          filename TEXT NOT NULL, imported_on TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,year INTEGER,month INTEGER,
          record_count INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS cash_support(id INTEGER PRIMARY KEY, source_file TEXT NOT NULL, row_number INTEGER,
          category TEXT, raw_date TEXT, amount REAL, received_by TEXT, type TEXT, note TEXT, extra_amount REAL, extra_note TEXT);
        ''')
        # Additive migration: retains all existing employee evaluations and cash records.
        existing_cols={r[1] for r in c.execute('PRAGMA table_info(cash_entries)')}
        for name in ('cash_source','payee','payment_method','invoice_no'):
            if name not in existing_cols:
                c.execute(f"ALTER TABLE cash_entries ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        c.executescript('''CREATE TABLE IF NOT EXISTS cash_line_items(
          id INTEGER PRIMARY KEY,entry_id INTEGER NOT NULL REFERENCES cash_entries(id) ON DELETE CASCADE,
          item_name TEXT NOT NULL,quantity REAL NOT NULL DEFAULT 1 CHECK(quantity>0),
          unit TEXT NOT NULL DEFAULT 'قطعة',unit_price REAL NOT NULL DEFAULT 0 CHECK(unit_price>=0),
          category TEXT NOT NULL DEFAULT '',notes TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_cash_line_items_entry ON cash_line_items(entry_id);
        CREATE TABLE IF NOT EXISTS cash_categories(id INTEGER PRIMARY KEY,name TEXT NOT NULL UNIQUE,active INTEGER NOT NULL DEFAULT 1);
        ''')
        for category in CATS:
            c.execute('INSERT OR IGNORE INTO cash_categories(name) VALUES(?)',(category,))
        if not c.execute('SELECT 1 FROM cash_imports LIMIT 1').fetchone():
            seedpath=os.path.join(BASE,'cash_seed.json')
            if os.path.exists(seedpath):
                with open(seedpath,encoding='utf8') as inp:
                    for bundle in json.load(inp):insert_bundle(c,bundle)
        if not c.execute('SELECT 1 FROM cash_support LIMIT 1').fetchone():
            refpath=os.path.join(BASE,'cash_detail_seed.json')
            if os.path.exists(refpath):
                with open(refpath,encoding='utf8') as inp:
                    for r in json.load(inp):
                        c.execute('INSERT INTO cash_support(source_file,row_number,category,raw_date,amount,received_by,type,note,extra_amount,extra_note) VALUES(?,?,?,?,?,?,?,?,?,?)',('Petty Cash in detail.xlsx',r['row'],r['category'],r['raw_date'],r['amount'],r['received_by'],r['type'],r['note'],r['extra_amount'],r['extra_note']))
        # Correct only unambiguous month-specific D/M-versus-M/D import mistakes.
        # Do not change the original raw date, manual edits, or money amounts.
        from cash_import import date_value
        for rec in c.execute("""SELECT e.id,e.entry_date,e.raw_date,e.date_quality,e.warning,m.year,m.month
                                FROM cash_entries e JOIN cash_months m ON m.id=e.month_id
                                WHERE e.raw_date<>'' AND e.source_row IS NOT NULL""").fetchall():
            corrected,quality,_=date_value(rec['raw_date'],rec['year'],rec['month'])
            if quality!='corrected' or corrected==rec['entry_date'] or rec['date_quality']=='corrected':
                continue
            # Only correct the historical D/M parsing result for that precise raw source.
            original_parts=rec['raw_date'].replace('-','/').split('/')
            if len(original_parts)!=3:continue
            try:
                old_day,old_month=map(int,original_parts[:2])
                old_year=int(original_parts[2]);old_year+=2000 if old_year<100 else 0
                if date(old_year,old_month,old_day).isoformat()!=rec['entry_date']:continue
            except ValueError:continue
            cleaned='؛ '.join(part.strip() for part in s(rec['warning']).split('؛')
                                if part.strip() and not any(part.strip().startswith(label) for label in
                                ('السنة لا تطابق سنة الملف','الشهر لا يطابق شهر الملف','التاريخ خارج الفترة المحاسبية')))
            c.execute('UPDATE cash_entries SET entry_date=?,date_quality=?,warning=? WHERE id=?',
                      (corrected,'corrected',cleaned,rec['id']))
            c.execute('INSERT INTO cash_audit(action,record_id,old_value,new_value) VALUES(?,?,?,?)',
                      ('auto_date_fix',rec['id'],rec['entry_date'],corrected))


def insert_bundle(c,b):
    if c.execute('SELECT 1 FROM cash_imports WHERE sha256=?',(b['hash'],)).fetchone():return False
    yr,mon=int(b['year']),int(b['month'])
    existing=c.execute('SELECT * FROM cash_months WHERE year=? AND month=?',(yr,mon)).fetchone()
    if existing and c.execute('SELECT 1 FROM cash_entries WHERE month_id=?',(existing['id'],)).fetchone():
        raise ValueError(f'{yr}-{mon:02d}: الشهر يحتوي بالفعل على حركات؛ لن يتم دمج الملف تلقائيًا خوفًا من التكرار')
    if existing:
        mid=existing['id'];c.execute('UPDATE cash_months SET opening=?,opening_manual=1,source_file=?,source_hash=?,source_closing=? WHERE id=?',(b['opening'],b['source_file'],b['hash'],b['source_closing'],mid))
    else:
        mid=c.execute('INSERT INTO cash_months(year,month,opening,opening_manual,source_closing,source_file,source_hash) VALUES(?,?,?,1,?,?,?)',(yr,mon,b['opening'],b['source_closing'],b['source_file'],b['hash'])).lastrowid
    for x in b['transactions']:
        c.execute('''INSERT INTO cash_entries(month_id,entry_date,raw_date,date_quality,voucher,description,category,cash_in,cash_out,category_details,other_details,source_balance,source_row,warning,note)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(mid,x['entry_date'],x['raw_date'],x['date_quality'],x['document_no'],x['description'],x['category'],x['cash_in'],x['cash_out'],json.dumps(x['details'],ensure_ascii=False),x['other_details'],s(x['source_balance']),x['row'],x['warning'],x['note']))
    c.execute('INSERT INTO cash_imports(sha256,filename,year,month,record_count) VALUES(?,?,?,?,?)',(b['hash'],b['source_file'],yr,mon,len(b['transactions'])))
    return True

def get_month(c,year,month,create=False):
    row=c.execute('SELECT * FROM cash_months WHERE year=? AND month=?',(year,month)).fetchone()
    if row or not create:return row
    prior=c.execute('SELECT * FROM cash_months WHERE (year<? OR (year=? AND month<?)) ORDER BY year DESC,month DESC LIMIT 1',(year,year,month)).fetchone()
    opening=0.0
    if prior:
        opening=round(prior['opening']+sum(x['cash_in']-x['cash_out'] for x in c.execute('SELECT cash_in,cash_out FROM cash_entries WHERE month_id=?',(prior['id'],))),2)
    c.execute('INSERT INTO cash_months(year,month,opening,note) VALUES(?,?,?,?)',(year,month,opening,'رصيد افتتاحي مبدئي من آخر شهر سابق مسجل؛ راجعه قبل الاعتماد'))
    return c.execute('SELECT * FROM cash_months WHERE year=? AND month=?',(year,month)).fetchone()

def ledger(c,m):
    entries=c.execute('SELECT * FROM cash_entries WHERE month_id=? ORDER BY id',(m['id'],)).fetchall()
    total_in=total_out=0
    rows=[]
    for e in entries:
        total_in+=e['cash_in'];total_out+=e['cash_out']
        rows.append({'entry':e,'balance':round(m['opening']+total_in-total_out,2)})
    return rows,round(total_in,2),round(total_out,2),round(m['opening']+total_in-total_out,2)

def validated_period():
    try:year=int(request.values.get('year',2026));month=int(request.values.get('month',date.today().month))
    except (ValueError,TypeError):abort(400)
    if not 2000<=year<=2100 or not 1<=month<=12:abort(400)
    return year,month

def selector(year,month,path='cash.ledger_page'):
    return '''<form method="get" action="{{url_for('cash.ledger_page')}}" class="fields noprint"><div><label>السنة</label><input name="year" type="number" min="2000" max="2100" value="{{year}}"></div><div><label>الشهر</label><select name="month">{% for i,name in months %}<option value="{{i}}" {{'selected' if i==month else ''}}>{{name}}</option>{% endfor %}</select></div><div><button class="btn">عرض الشهر</button></div></form>'''

def advance_for_entry(c, entry_id):
    """Linked employee advance for a MAIN-cash disbursement, never a second expense."""
    advance=c.execute("""SELECT a.*, e.name employee_name FROM staff_advances a
        JOIN employees e ON e.id=a.employee_id WHERE a.cash_entry_id=?""",(entry_id,)).fetchone()
    if advance is None:
        return None
    spending=c.execute("""SELECT * FROM staff_spending WHERE advance_id=?
        ORDER BY spend_date,id""",(advance['id'],)).fetchall()
    returned=c.execute('SELECT COALESCE(SUM(amount_cents),0) FROM advance_returns WHERE advance_id=?',(advance['id'],)).fetchone()[0]
    used=sum(x['amount_cents'] for x in spending if x['status']!='rejected')
    return {'advance':advance,'spending':spending,'used':used/100,
            'returned':returned/100,'remaining':(advance['amount_cents']-used-returned)/100}


def monthly_staff_spending(c,year,month):
    """All employee purchases by purchase date (even if advance was issued in another month)."""
    start=f'{year}-{month:02d}-01'
    end=f'{year+1}-01-01' if month==12 else f'{year}-{month+1:02d}-01'
    entries=c.execute("""SELECT s.*,a.cash_entry_id,a.paid_date,a.amount_cents,
       e.name employee_name,a.id advance_no FROM staff_spending s
       JOIN staff_advances a ON a.id=s.advance_id
       JOIN employees e ON e.id=a.employee_id
       WHERE s.spend_date>=? AND s.spend_date<? ORDER BY s.spend_date,s.id""",(start,end)).fetchall()
    totals={k:sum(x['amount_cents'] for x in entries if x['status']==k)/100
            for k in ('pending','approved','rejected')}
    return entries,totals

def shared(**kw):return dict(kw,months=list(enumerate(MONTHS,1)),money=fmoney)

@bp.route('/')
def home():
    # Treasury now opens on the statement of consecutive settlement periods (no monthly summary rows).
    return redirect(url_for('settlements.home'))
    year=int(request.args.get('year',2026)) if request.args.get('year','2026').isdigit() else 2026
    if not 2000<=year<=2100:abort(400)
    with cdb() as c:
        months=[]
        for m in c.execute('SELECT * FROM cash_months WHERE year=? ORDER BY month',(year,)):
            _,received,paid,balance=ledger(c,m)
            spending,spending_totals=monthly_staff_spending(c,year,m['month'])
            months.append(dict(month=m,received=received,paid=paid,balance=balance,
                staff_spent=spending_totals['pending']+spending_totals['approved'],
                staff_approved=spending_totals['approved'],
                staff_pending=spending_totals['pending'],
                diff=(round(balance-m['source_closing'],2) if m['source_closing'] is not None else None)))
    all_in=sum(x['received'] for x in months);all_out=sum(x['paid'] for x in months)
    return page('حركة النقدية والعهدة بالفرع','''<div class="card"><div class="actions noprint"><a class="btn" href="{{url_for('cash.ledger_page',year=year,month=11)}}">كشف الحركات اليومي</a><a class="btn" href="{{url_for('cash.daily_entry')}}">+ إدخال بيانات يومية</a><a class="btn secondary" href="{{url_for('cash.import_page')}}">استيراد Excel</a><a class="btn secondary" href="{{url_for('cash.support_page')}}">بيانات مساندة</a><a class="btn" href="{{url_for('settlements.home')}}">تسويات العهدة</a><a class="btn secondary" href="{{url_for('cash.backup')}}">نسخة احتياطية</a></div><form method="get" class="fields"><div><label>سنة التقرير</label><input type="number" name="year" value="{{year}}" min="2000" max="2100"></div><div><button class="btn">عرض</button></div></form></div>
    <div class="grid"><div class="stat"><span>إجمالي الإضافات</span><b>{{money(all_in)}}</b></div><div class="stat"><span>إجمالي المصروفات</span><b>{{money(all_out)}}</b></div><div class="stat"><span>صافي التدفق للسنة</span><b>{{money(all_in-all_out)}}</b></div><div class="stat"><span>الأشهر المسجلة</span><b>{{items|length}}</b></div></div>
    <div class="card"><h2>الملخص الشهري – {{year}}</h2><p class="muted">الأرصدة الافتتاحية مأخوذة من كشوف كل شهر. صافي التدفق = وارد − منصرف، وليس صافي الربح المحاسبي. الرصيد السالب يمثل عجزًا نقديًا يحتاج تسوية وليس خسارة أرباح بالضرورة.</p><div class="tablewrap"><table><thead><tr><th>الشهر</th><th>افتتاحي</th><th>الوارد</th><th>المنصرف من الرئيسية (يشمل تسليم العهد)</th><th>مصروفات الموظفين من العهد</th><th>الصافي</th><th>الختامي</th><th>مطابقة الأصل</th><th></th></tr></thead><tbody>{% for x in items %}<tr><td>{{months[x.month.month-1][1]}}</td><td>{{money(x.month.opening)}}</td><td>{{money(x.received)}}</td><td>{{money(x.paid)}}</td><td><a href="{{url_for('cash.ledger_page',year=year,month=x.month.month)}}#staff-expenses">{{money(x.staff_spent)}}</a> <small class="muted">(معتمد {{money(x.staff_approved)}} / معلق {{money(x.staff_pending)}})</small></td><td>{{money(x.received-x.paid)}}</td><td class="{{'negative' if x.balance<0 else ''}}">{{money(x.balance)}}</td><td>{{'—' if x.diff is none else ('مطابق' if x.diff==0 else 'فرق '+money(x.diff))}}</td><td><a href="{{url_for('cash.ledger_page',year=year,month=x.month.month)}}">فتح</a></td></tr>{% endfor %}</tbody></table></div></div>''',**shared(year=year,items=months,all_in=all_in,all_out=all_out))

@bp.route('/ledger',methods=['GET','POST'])
def ledger_page():
    year,month=validated_period()
    if request.method=='GET':
        from settlements import month_redirect
        target=month_redirect(year,month)
        if target:return target
    with cdb() as c:
        m=get_month(c,year,month,create=True)
        if request.method=='POST':
            act=request.form.get('action','add')
            if act=='opening':
                try:opening=round(float(request.form.get('opening','')),2)
                except ValueError:abort(400)
                if abs(opening)>1e12:abort(400)
                c.execute('UPDATE cash_months SET opening=?,opening_manual=1,note=? WHERE id=?',(opening,s(request.form.get('note')),m['id']))
                c.execute('INSERT INTO cash_audit(action,record_id,old_value,new_value) VALUES(?,?,?,?)',('opening',m['id'],json.dumps({'opening':m['opening']},ensure_ascii=False),json.dumps({'opening':opening,'note':s(request.form.get('note'))},ensure_ascii=False)))
            elif act=='add':save_entry(c,m)
            else:abort(400)
            c.commit();flash('تم حفظ البيانات بنجاح.');return redirect(url_for('cash.ledger_page',year=year,month=month))
        m=get_month(c,year,month)
        items,total_in,total_out,closing=ledger(c,m)
        category_totals=defaultdict(float)
        for x in items:
            if x['entry']['cash_out']:category_totals[x['entry']['category']]+=x['entry']['cash_out']
        categories_summary=sorted(category_totals.items(),key=lambda pair:-pair[1])
        days=defaultdict(lambda:[0.0,0.0])
        for x in items:
            e=x['entry'];days[e['entry_date']][0]+=e['cash_in'];days[e['entry_date']][1]+=e['cash_out']
        daily=[(k,round(v[0],2),round(v[1],2)) for k,v in sorted(days.items())]
        flags=sum(bool(x['entry']['warning']) for x in items)
        prev=c.execute('SELECT * FROM cash_months WHERE (year<? OR (year=? AND month<?)) ORDER BY year DESC,month DESC LIMIT 1',(year,year,month)).fetchone()
        prior_balance=ledger(c,prev)[3] if prev else None
        continuity=round(m['opening']-prior_balance,2) if prior_balance is not None else None
        staff_expenses,staff_totals=monthly_staff_spending(c,year,month)
        linked_advances={r['cash_entry_id']:r for r in c.execute('SELECT a.id,a.cash_entry_id,e.name employee_name FROM staff_advances a JOIN employees e ON e.id=a.employee_id WHERE a.cash_entry_id IS NOT NULL')}
        advance_expenses_by_entry={r['cash_entry_id']:r['spent_cents']/100 for r in c.execute("""SELECT a.cash_entry_id,
            COALESCE(SUM(CASE WHEN s.status!='rejected' THEN s.amount_cents ELSE 0 END),0) spent_cents
            FROM staff_advances a LEFT JOIN staff_spending s ON s.advance_id=a.id
            WHERE a.cash_entry_id IS NOT NULL GROUP BY a.id,a.cash_entry_id""")}

    form=selector(year,month)
    return page('كشف الخزينة اليومي – '+MONTHS[month-1]+' '+str(year),'''
    <div class="card">'''+form+'''<div class="actions noprint"><a class="btn secondary" href="{{url_for('cash.home',year=year)}}">الملخص السنوي</a><a class="btn" href="{{url_for('cash.daily_entry',year=year,month=month)}}">إدخال حركة تفصيلية</a><a class="btn secondary" href="{{url_for('cash.xlsx_export',year=year,month=month)}}">تنزيل Excel تفصيلي XLSX</a><a class="btn secondary" href="{{url_for('cash.csv_export',year=year,month=month)}}">تصدير CSV إلى Excel</a><button type="button" class="btn secondary" onclick="window.print()">طباعة الكشف</button></div></div>
    <div class="grid"><div class="stat"><span>رصيد أول المدة</span><b>{{money(m.opening)}}</b></div><div class="stat"><span>إجمالي الوارد</span><b>{{money(total_in)}}</b></div><div class="stat"><span>إجمالي المنصرف</span><b>{{money(total_out)}}</b></div><div class="stat"><span>رصيد آخر المدة</span><b class="{{'negative' if closing<0 else ''}}">{{money(closing)}}</b></div></div>
    {% if flags %}<div class="alert">يوجد {{flags}} حركة بها تنبيهات تخص التواريخ أو تفاصيل المصروفات؛ راجع عمود الملاحظات.</div>{% endif %}
    {% if m.source_closing is not none and (closing-m.source_closing)|abs>0.01 %}<div class="alert">تحذير: الرصيد المحسوب {{money(closing)}} لا يطابق رصيد ملف Excel الأصلي {{money(m.source_closing)}}. الفرق {{money(closing-m.source_closing)}}.</div>{% endif %}
    {% if continuity is not none and continuity|abs>0.01 %}<div class="alert">مراجعة ترحيل الرصيد: رصيد آخر شهر سابق {{money(prior_balance)}} بينما افتتاحي هذا الشهر {{money(m.opening)}}، الفرق {{money(continuity)}}. قد توجد حركة تسوية أو شهر مفقود.</div>{% endif %}
    <div class="card noprint"><h2>إضافة حركة جديدة</h2><form method="post"><input type="hidden" name="action" value="add"><div class="fields"><div><label>التاريخ</label><input type="date" name="entry_date" value="{{year}}-{{'%02d'|format(month)}}-{{'%02d'|format(default_day)}}" required></div><div><label>رقم إذن الصرف</label><input name="voucher"></div><div><label>البيان</label><input name="description" required placeholder="مثال: شحن كارت الكهرباء"></div><div><label>التصنيف</label><input name="category" list="catlist" placeholder="حدد أو اكتب تصنيفًا"></div><div><label>إضافة نقدية (وارد)</label><input type="number" step="0.01" min="0" name="cash_in" value="0"></div><div><label>مصروف (منصرف)</label><input type="number" step="0.01" min="0" name="cash_out" value="0"></div><div><label>مصدر النقدية</label><input name="cash_source"></div><div><label>المستلم / المورد</label><input name="payee"></div><div><label>رقم الفاتورة</label><input name="invoice_no"></div><div><label>ملاحظات</label><input name="note"></div><div><button class="btn">حفظ الحركة</button></div></div></form><datalist id="catlist">{% for cat in cats %}<option value="{{cat}}">{% endfor %}</datalist></div>
    <div class="card"><h2>كشف الحركة بنمط Excel ({{items|length}} حركة)</h2><div class="tablewrap"><table class="ledger"><thead><tr><th>م</th><th>التاريخ</th><th>رقم الإذن</th><th>البيان</th><th>البند</th><th>المستلم / المورد</th><th>مصدر النقدية</th><th>وارد</th><th>منصرف الرئيسية</th><th>المصروف من العهدة (للمراجعة فقط)</th><th>الرصيد المتراكم</th><th>ملاحظات / مصدر</th><th class="noprint">تعديل</th></tr></thead><tbody><tr><td>—</td><td colspan="9">رصيد أول المدة</td><td>{{money(m.opening)}}</td><td colspan="2"></td></tr>{% for x in items %}{% set e=x.entry %}<tr><td>{{loop.index}}</td><td class="nowrap">{{e.entry_date}}{% if e.date_quality!='exact' %}<small class="muted">(تاريخ تقديري)</small>{% endif %}</td><td>{{e.voucher}}</td><td>{{e.description}}{% if e.id in linked_advances %}<div><a href="{{url_for('cash.detail_page',entry_id=e.id)}}">تفاصيل عهدة {{linked_advances[e.id].employee_name}} #{{linked_advances[e.id].id}}</a></div>{% endif %}</td><td>{{e.category}}</td><td>{{e.payee or '—'}}</td><td>{{e.cash_source or '—'}}</td><td>{{money(e.cash_in) if e.cash_in else '—'}}</td><td>{{money(e.cash_out) if e.cash_out else '—'}}</td><td>{% if e.id in advance_expenses_by_entry %}<a href="{{url_for('cash.detail_page',entry_id=e.id)}}">{{money(advance_expenses_by_entry[e.id])}}</a>{% else %}—{% endif %}</td><td class="{{'negative' if x.balance<0 else ''}}">{{money(x.balance)}}</td><td><div class="muted">{{e.note}}</div>{% if e.warning %}<div class="negative">{{e.warning}}</div>{% endif %}{% if e.raw_date and e.raw_date!=e.entry_date %}<small class="muted">المصدر: {{e.raw_date}}</small>{% endif %}</td><td class="noprint"><a href="{{url_for('cash.edit_page',entry_id=e.id)}}">تعديل</a> · <a href="{{url_for('cash.detail_page',entry_id=e.id)}}">تفاصيل</a></td></tr>{% endfor %}</tbody><tfoot><tr><th colspan="7">الإجمالي / رصيد نهاية الشهر</th><th>{{money(total_in)}}</th><th>{{money(total_out)}}</th><th>غير مضاف للمنصرف</th><th>{{money(closing)}}</th><th colspan="2"></th></tr></tfoot></table></div></div>
    <div class="card"><h2>تجميع الحركات حسب التاريخ</h2><div class="tablewrap"><table><thead><tr><th>اليوم</th><th>إجمالي الوارد</th><th>إجمالي المنصرف</th><th>الصافي</th></tr></thead><tbody>{% for d,inc,out in daily %}<tr><td>{{d}}</td><td>{{money(inc)}}</td><td>{{money(out)}}</td><td>{{money(inc-out)}}</td></tr>{% endfor %}</tbody></table></div><p class="muted">الحركات مجهولة التاريخ تظهر في اليوم الأول من الشهر بصورة مؤقتة مع تنبيه؛ لا تعتمد تقارير اليوم قبل تصحيح تواريخ المصدر.</p></div>
    <div class="card" id="staff-expenses"><h2>مصروفات الموظفين من العهد خلال الشهر</h2>
    <p class="muted">هذه تفاصيل ما صرفه الموظفون فعليًا من العهد، وهي للعرض والمراجعة فقط. لا تُضاف إلى إجمالي منصرف الخزينة الرئيسية لأن تسليم العهدة سُجل عند الصرف من الرئيسية. المصروفات المرفوضة لا تُحتسب في الإجمالي.</p>
    <div class="grid"><div class="stat"><span>مصروفات معتمدة</span><b>{{money(staff_totals.approved)}}</b></div><div class="stat"><span>مصروفات معلقة</span><b>{{money(staff_totals.pending)}}</b></div><div class="stat"><span>إجمالي غير المرفوض</span><b>{{money(staff_totals.approved+staff_totals.pending)}}</b></div></div>
    <div class="tablewrap"><table><thead><tr><th>التاريخ</th><th>الموظف</th><th>رقم العهدة</th><th>المورد / المستلم</th><th>البند</th><th>البيان</th><th>المبلغ</th><th>حالة الاعتماد</th><th>تفاصيل</th></tr></thead><tbody>
    {% for s in staff_expenses %}<tr><td>{{s.spend_date}}</td><td>{{s.employee_name}}</td><td>{{s.advance_no}}</td><td>{{s.payee}}</td><td>{{s.category}}</td><td>{{s.description}}</td><td>{{money(s.amount_cents/100)}}</td><td>{{'معتمد' if s.status=='approved' else ('معلق' if s.status=='pending' else 'مرفوض')}}</td><td><a href="{{url_for('allowances.detail',advance_id=s.advance_no)}}">فتح العهدة</a></td></tr>
    {% else %}<tr><td colspan="9">لا توجد مصروفات عهدة مسجلة خلال هذا الشهر.</td></tr>{% endfor %}</tbody></table></div></div>
    <div class="card"><h2>توزيع المصروفات حسب البند</h2><div class="tablewrap"><table><thead><tr><th>التصنيف</th><th>الإجمالي</th><th>نسبة من المصروفات</th></tr></thead><tbody>{% for label,amount in categories_summary %}<tr><td>{{label}}</td><td>{{money(amount)}}</td><td>{{"%.1f"|format(amount/total_out*100 if total_out else 0)}}%</td></tr>{% endfor %}</tbody></table></div><p class="muted">التصنيفات تُستخرج من البيانات الأصلية ويمكن تعديلها لكل حركة. تصنيفات «مصروفات أخرى» قد تحتاج مراجعة إضافية.</p></div>
    <div class="card noprint"><h2>ضبط رصيد أول المدة</h2><form method="post" class="fields"><input type="hidden" name="action" value="opening"><div><label>الرصيد الافتتاحي (يمكن أن يكون سالبًا)</label><input type="number" name="opening" step="0.01" value="{{m.opening}}" required></div><div><label>سبب التعديل / ملاحظة</label><input name="note" value="{{m.note}}"></div><div><button class="btn secondary">حفظ الرصيد</button></div></form><p class="muted">سيعاد احتساب أرصدة جميع الحركات من الرصيد الجديد. هذا لا يغيّر الرصيد الافتتاحي للشهور التالية تلقائيًا؛ ستظهر تنبيهات عدم التطابق عند الحاجة.</p></div>
    ''',**shared(year=year,month=month,m=m,items=items,total_in=total_in,total_out=total_out,closing=closing,days=daily,daily=daily,flags=flags,continuity=continuity,prior_balance=prior_balance,categories_summary=categories_summary,default_day=min(date.today().day,calendar.monthrange(year,month)[1]),cats=CATS,staff_expenses=staff_expenses,staff_totals=staff_totals,linked_advances=linked_advances,advance_expenses_by_entry=advance_expenses_by_entry))

def save_entry(c,m,entry_id=None):
    desc=s(request.form.get('description')).strip();cat=s(request.form.get('category')).strip() or 'مصروفات أخرى'
    stamp=s(request.form.get('entry_date')).strip()
    try:
        d=date.fromisoformat(stamp);amount_in=round(float(request.form.get('cash_in') or 0),2);amount_out=round(float(request.form.get('cash_out') or 0),2)
    except (ValueError,TypeError):abort(400)
    if not desc or len(desc)>500 or len(cat)>100 or len(s(request.form.get('note')))>2000 or amount_in<0 or amount_out<0 or amount_in>1e12 or amount_out>1e12 or (amount_in==0 and amount_out==0) or (amount_in and amount_out):abort(400)
    # A neighboring accounting month (even Dec/Jan across a year) is allowed.
    distance=abs((d.year*12+d.month)-(m['year']*12+m['month']))
    warning='التاريخ خارج الفترة المحاسبية المختارة' if distance>1 else '' 
    params=(stamp,stamp,'exact',s(request.form.get('voucher')).strip()[:80],desc,cat,amount_in,amount_out,warning,s(request.form.get('note')).strip())
    cash_source=s(request.form.get('cash_source')).strip()[:180]
    payee=s(request.form.get('payee')).strip()[:180]
    payment_method=s(request.form.get('payment_method')).strip()[:80]
    invoice_no=s(request.form.get('invoice_no')).strip()[:80]
    if entry_id is None:
        c.execute('INSERT INTO cash_entries(month_id,entry_date,raw_date,date_quality,voucher,description,category,cash_in,cash_out,warning,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(m['id'],)+params)
        created_id=c.execute('SELECT last_insert_rowid()').fetchone()[0]
        c.execute('UPDATE cash_entries SET cash_source=?,payee=?,payment_method=?,invoice_no=? WHERE id=?',
                  (cash_source,payee,payment_method,invoice_no,created_id))
    else:
        old=c.execute('SELECT * FROM cash_entries WHERE id=? AND month_id=?',(entry_id,m['id'])).fetchone()
        if not old:abort(404)
        # Drop obsolete date warnings after editing, retaining unrelated expense warnings.
        date_warnings=('السنة لا تطابق سنة الملف','الشهر لا يطابق شهر الملف','التاريخ خارج الفترة المحاسبية المختارة','تاريخ غير مفهوم:','التاريخ غير موجود في المصدر')
        parts=[part.strip() for part in s(old['warning']).split('؛') if part.strip()]
        preserved_warning='؛ '.join(part for part in parts if not any(part.startswith(w) for w in date_warnings))
        if warning:preserved_warning=(preserved_warning+'؛ ' if preserved_warning else '')+warning
        newparams=(stamp,old['raw_date'],'exact',s(request.form.get('voucher')).strip()[:80],desc,cat,amount_in,amount_out,preserved_warning,s(request.form.get('note')).strip())
        c.execute('UPDATE cash_entries SET entry_date=?,raw_date=?,date_quality=?,voucher=?,description=?,category=?,cash_in=?,cash_out=?,warning=?,note=? WHERE id=? AND month_id=?',newparams+(entry_id,m['id']))
        c.execute('UPDATE cash_entries SET cash_source=?,payee=?,payment_method=?,invoice_no=? WHERE id=?',
                  (cash_source,payee,payment_method,invoice_no,entry_id))
        c.execute('INSERT INTO cash_audit(action,record_id,old_value,new_value) VALUES(?,?,?,?)',('edit',entry_id,json.dumps(dict(old),ensure_ascii=False),json.dumps({'date':stamp,'voucher':newparams[3],'description':desc,'category':cat,'cash_in':amount_in,'cash_out':amount_out,'note':newparams[9]},ensure_ascii=False)))

@bp.route('/entry/<int:entry_id>/edit',methods=['GET','POST'])
def edit_page(entry_id):
    with cdb() as c:
        e=c.execute('SELECT e.*,m.year,m.month FROM cash_entries e JOIN cash_months m ON m.id=e.month_id WHERE e.id=?',(entry_id,)).fetchone()
        if not e:abort(404)
        # A cash transfer linked to an advance must be corrected in the advance workflow,
        # not edited or deleted in isolation (which would corrupt the employee subledger).
        linked=c.execute('SELECT 1 FROM staff_advances WHERE cash_entry_id=? UNION SELECT 1 FROM advance_returns WHERE cash_entry_id=?',(entry_id,entry_id)).fetchone()
        if linked:
            flash('هذه الحركة مرتبطة بعهدة موظف ولا يمكن تعديلها أو حذفها من كشف الخزينة؛ راجع قسم العهد.')
            return redirect(url_for('allowances.home'))
        m=c.execute('SELECT * FROM cash_months WHERE id=?',(e['month_id'],)).fetchone()
        if request.method=='POST':
            if request.form.get('action')=='delete':
                if not manager_like():abort(403)
                c.execute('INSERT INTO cash_audit(action,record_id,old_value,new_value) VALUES(?,?,?,?)',('delete',entry_id,json.dumps(dict(e),ensure_ascii=False),'{}'))
                c.execute('DELETE FROM cash_entries WHERE id=?',(entry_id,))
            else:save_entry(c,m,entry_id)
            c.commit();flash('تم تحديث الحركة');return redirect(url_for('cash.ledger_page',year=m['year'],month=m['month']))
    return page('تعديل حركة مالية رقم '+str(entry_id),'''<div class="card"><p>يمكن تعديل أي قيمة مستوردة. حافظ على تاريخ الحركة ورقم الإذن، وراجع أثر التعديل على الرصيد.</p><form method="post"><div class="fields"><div><label>التاريخ</label><input name="entry_date" type="date" value="{{e.entry_date}}" required></div><div><label>رقم الإذن</label><input name="voucher" value="{{e.voucher}}"></div><div><label>البيان</label><input name="description" value="{{e.description}}" required></div><div><label>التصنيف</label><input name="category" list="cats" value="{{e.category}}"></div><div><label>الوارد</label><input type="number" name="cash_in" step="0.01" min="0" value="{{e.cash_in}}"></div><div><label>المنصرف</label><input type="number" name="cash_out" step="0.01" min="0" value="{{e.cash_out}}"></div><div><label>مصدر النقدية / جهة التحويل</label><input name="cash_source" value="{{e.cash_source}}"></div><div><label>المستلم / المورد</label><input name="payee" value="{{e.payee}}"></div><div><label>طريقة الدفع</label><input name="payment_method" value="{{e.payment_method}}"></div><div><label>رقم الفاتورة</label><input name="invoice_no" value="{{e.invoice_no}}"></div><div><label>ملاحظة</label><textarea name="note">{{e.note}}</textarea></div></div><datalist id="cats">{% for c in categories %}<option value="{{c}}">{% endfor %}</datalist><button class="btn">حفظ التعديل</button> <a class="btn secondary" href="{{url_for('cash.ledger_page',year=e.year,month=e.month)}}">إلغاء</a></form><p><a class="btn secondary" href="{{url_for('cash.detail_page',entry_id=e.id)}}">تفاصيل المشتريات والبنود</a></p><hr>{% if manager %}<form method="post" onsubmit="return confirm('تأكيد حذف هذه الحركة؟')"><input type="hidden" name="action" value="delete"><button class="btn danger">حذف الحركة</button></form>{% endif %}<p class="muted">البيانات الأصلية: الملف الصف {{e.source_row or 'إضافة يدوية'}}، التاريخ {{e.raw_date}}، الرصيد الأصلي {{e.source_balance}}.</p></div>''',e=e,categories=CATS,manager=manager_like())

@bp.route('/import',methods=['GET','POST'])
def import_page():
    if request.method=='POST':
        uploaded=request.files.get('file')
        if not uploaded or not uploaded.filename or not uploaded.filename.lower().endswith('.xlsx'):abort(400)
        data=uploaded.read(8_000_001)
        if len(data)>8_000_000:abort(413)
        try:year=int(request.form.get('year'));month=int(request.form.get('month'))
        except (TypeError,ValueError):abort(400)
        if not 2000<=year<=2100 or not 1<=month<=12:abort(400)
        sha=hashlib.sha256(data).hexdigest()
        with cdb() as c:
            if c.execute('SELECT 1 FROM cash_imports WHERE sha256=?',(sha,)).fetchone():
                flash('هذا الملف مستورد من قبل، لم تتم إضافة نسخ مكررة.');return redirect(url_for('cash.import_page'))
        from io import BytesIO
        # Parse before saving, and don't commit on validation failure.
        try:
            if request.form.get('format')=='details':
                details=parse_details(BytesIO(data));bundle=None
            else:
                bundle=parse_month(BytesIO(data),year,month,uploaded.filename);details=None
        except Exception as exc:
            flash('تعذر قراءة الملف: '+str(exc)[:300]);return redirect(url_for('cash.import_page'))
        os.makedirs(os.path.join(BASE,'cash_sources'),exist_ok=True)
        dest=os.path.join(BASE,'cash_sources',sha[:12]+'_'+secure_filename(uploaded.filename))
        if not dest.endswith('.xlsx'):dest+='.xlsx'
        with cdb() as c:
            try:
                if bundle:
                    insert_bundle(c,bundle)
                else:
                    for row in details:
                        c.execute('INSERT INTO cash_support(source_file,row_number,category,raw_date,amount,received_by,type,note,extra_amount,extra_note) VALUES(?,?,?,?,?,?,?,?,?,?)',(uploaded.filename,row['row'],row['category'],row['raw_date'],row['amount'],row['received_by'],row['type'],row['note'],row['extra_amount'],row['extra_note']))
                    c.execute('INSERT INTO cash_imports(sha256,filename,year,month,record_count) VALUES(?,?,?,?,?)',(sha,uploaded.filename,year,month,len(details)))
                c.commit()
            except (ValueError,sqlite3.Error) as exc:
                c.rollback();flash('لم يتم الاستيراد: '+str(exc));return redirect(url_for('cash.import_page'))
        with open(dest,'wb') as out:out.write(data)
        flash('تم استيراد '+str(len(bundle['transactions']) if bundle else len(details))+' سجلًا وحفظ الملف الأصلي.')
        return redirect(url_for('cash.ledger_page',year=year,month=month) if bundle else url_for('cash.support_page'))
    with cdb() as c:imports=c.execute('SELECT * FROM cash_imports ORDER BY year,month,id').fetchall()
    return page('استيراد ملفات الخزينة من Excel','''<div class="card"><h2>تحميل كشف شهر جديد أو سنة جديدة</h2><p>يقبل الملف بنفس تصميم Petty Cash (ورقة الكشف الثانية). اختر السنة والشهر المحاسبيين بنفسك لأن بعض عناوين الملفات أو التواريخ لا تطابق الفترة.</p><form method="post" enctype="multipart/form-data" class="fields"><div><label>الملف</label><input type="file" name="file" accept=".xlsx" required></div><div><label>نوع الملف</label><select name="format"><option value="monthly">كشف خزينة شهري</option><option value="details">تفاصيل مساندة فقط (لا تُحتسب نقديًا)</option></select></div><div><label>السنة</label><input name="year" type="number" value="2026" min="2000" max="2100" required></div><div><label>الشهر</label><select name="month">{% for m,name in months %}<option value="{{m}}">{{name}}</option>{% endfor %}</select></div><div><button class="btn">استيراد وحفظ</button></div></form><p class="muted">لن يكرر النظام الملف المستورد مسبقًا. لا يمكن دمج ملفين في شهر توجد به حركات تلقائيًا؛ أضف الحركات الجديدة يدويًا أو راجع الملف أولًا.</p></div><div class="card"><h2>سجل ملفات الاستيراد</h2><div class="tablewrap"><table><tr><th>الملف</th><th>السنة</th><th>الشهر</th><th>عدد السجلات</th><th>وقت الاستيراد</th></tr>{% for i in imports %}<tr><td>{{i.filename}}</td><td>{{i.year}}</td><td>{{i.month}}</td><td>{{i.record_count}}</td><td>{{i.imported_on}}</td></tr>{% endfor %}</table></div></div>''',imports=imports,months=list(enumerate(MONTHS,1)))

@bp.route('/support')
def support_page():
    with cdb() as c:rows=c.execute('SELECT * FROM cash_support ORDER BY id').fetchall()
    return page('كشف التفاصيل المساند','''<div class="card"><p>تم حفظ بيانات <strong>Petty Cash in detail.xlsx</strong> كمرجع منفصل. قد تتداخل هذه البنود مع كشوف الأشهر؛ لذلك لا تضاف إلى إجمالي الوارد والمنصرف حتى تتم المطابقة.</p><div class="tablewrap"><table><tr><th>الصف</th><th>البند</th><th>التاريخ الأصلي</th><th>المبلغ</th><th>المستلم</th><th>النوع</th><th>ملاحظات</th><th>مبلغ إضافي</th></tr>{% for x in rows %}<tr><td>{{x.row_number}}</td><td>{{x.category}}</td><td>{{x.raw_date}}</td><td>{{money(x.amount)}}</td><td>{{x.received_by}}</td><td>{{x.type}}</td><td>{{x.note}} {{x.extra_note}}</td><td>{{money(x.extra_amount)}}</td></tr>{% endfor %}</table></div></div>''',rows=rows,money=fmoney)

@bp.route('/export.csv')
def csv_export():
    year,month=validated_period()
    with cdb() as c:
        m=get_month(c,year,month)
        if not m:abort(404)
        items,ins,outs,end=ledger(c,m)
    buffer=io.StringIO();out=csv.writer(buffer)
    out.writerow(['التاريخ','رقم الإذن','البيان','التصنيف','الوارد','المنصرف','الرصيد','الملاحظات','تحذيرات','التاريخ بالمصدر'])
    out.writerow(['','','رصيد أول المدة','','','',m['opening'],'','',''])
    for x in items:
        e=x['entry'];out.writerow([e['entry_date'],e['voucher'],e['description'],e['category'],e['cash_in'],e['cash_out'],x['balance'],e['note'],e['warning'],e['raw_date']])
    out.writerow(['','','الإجمالي','',ins,outs,end,'','',''])
    return Response('\ufeff'+buffer.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename=SMART_PettyCash_{year}_{month:02d}.csv'})

@bp.route('/backup')
def backup():
    handle=tempfile.NamedTemporaryFile(prefix='SMART_backup_',suffix='.sqlite3',delete=False)
    handle.close()
    with sqlite3.connect(DB) as src,sqlite3.connect(handle.name) as dst:src.backup(dst)
    with open(handle.name,'rb') as source:content=source.read()
    os.unlink(handle.name)
    return Response(content,mimetype='application/octet-stream',headers={'Content-Disposition':'attachment; filename=SMART_AllData_Backup_'+date.today().isoformat()+'.sqlite3'})



@bp.route('/daily-entry',methods=['GET','POST'])
def daily_entry():
    """Dedicated source-of-truth transaction entry screen, used by all reports."""
    year,month=validated_period()
    if request.method=='POST':
        with cdb() as c:
            m=get_month(c,year,month,create=True)
            save_entry(c,m)
            entry_id=c.execute('SELECT last_insert_rowid()').fetchone()[0]
            c.execute('INSERT INTO cash_audit(action,record_id,new_value) VALUES(?,?,?)',
                      ('create',entry_id,json.dumps({'source':'daily-entry','date':request.form.get('entry_date'),
                      'description':request.form.get('description'),'cash_in':request.form.get('cash_in'),
                      'cash_out':request.form.get('cash_out')},ensure_ascii=False)))
            c.commit()
        flash('تم حفظ الحركة في كشف الشهر. يمكنك الآن إضافة أصناف مشتريات مفصلة.')
        if float(request.form.get('cash_out') or 0)>0:
            return redirect(url_for('cash.detail_page',entry_id=entry_id))
        return redirect(url_for('cash.ledger_page',year=year,month=month))
    with cdb() as c:
        categories=[r['name'] for r in c.execute('SELECT name FROM cash_categories WHERE active=1 ORDER BY name')]
    return page('شاشة إدخال حركة النقدية اليومية','''<div class="card"><p>هذه هي شاشة إدخال البيانات الأصلية. كل حركة تحفظ هنا تظهر تلقائيًا في كشف الشهر، والتقرير السنوي، وملف Excel. يتم تسجيل الوارد أو المنصرف فقط في كل حركة.</p><form method="get" class="fields"><div><label>السنة</label><input type="number" name="year" value="{{year}}" min="2000" max="2100"></div><div><label>الشهر</label><select name="month">{% for i,n in months %}<option value="{{i}}" {{'selected' if i==month else ''}}>{{n}}</option>{% endfor %}</select></div><button class="btn secondary">فتح الفترة</button></form></div>
    <div class="card"><h2>حركة جديدة — {{months[month-1][1]}} {{year}}</h2><form method="post" action="{{url_for('cash.daily_entry',year=year,month=month)}}"><div class="fields"><div><label>تاريخ الحركة</label><input type="date" name="entry_date" value="{{default_date}}" required></div><div><label>رقم الإيصال / الإذن</label><input name="voucher"></div><div><label>الوصف / سبب العملية</label><input name="description" required></div><div><label>نوع البند / المصروف</label><input name="category" list="cat-options" required placeholder="مثال: صيانة، مواصلات، كهرباء"></div><div><label>المبلغ الوارد إلى الخزينة (جنيه)</label><input type="number" name="cash_in" step="0.01" min="0" value="0"></div><div><label>المبلغ المنصرف من الخزينة (جنيه)</label><input type="number" name="cash_out" step="0.01" min="0" value="0"></div><div><label>جهة ورود الأموال / المصدر</label><input name="cash_source" placeholder="الإدارة الرئيسية، تسوية، عهدة ..."></div><div><label>المورد / الشخص المستلم</label><input name="payee" placeholder="اسم المستلم أو الجهة"></div><div><label>طريقة الدفع</label><select name="payment_method"><option value="نقدي">نقدي</option><option value="تحويل">تحويل</option><option value="أخرى">أخرى</option></select></div><div><label>رقم الفاتورة / المرجع</label><input name="invoice_no"></div><div><label>ملاحظات</label><textarea name="note"></textarea></div></div><datalist id="cat-options">{% for c in categories %}<option value="{{c}}">{% endfor %}</datalist><button class="btn">حفظ الحركة وإدراجها بالكشف</button></form><p class="muted">بعد حفظ أي مصروف ستظهر شاشة تفصيل الأصناف: اسم ما تم شراؤه والكمية وسعر الوحدة. يمكن مراجعة الفرق بين مجموع الأصناف وإجمالي المصروف.</p></div>
    <div class="card"><div class="actions"><a class="btn secondary" href="{{url_for('cash.ledger_page',year=year,month=month)}}">كشف الشهر</a><a class="btn secondary" href="{{url_for('cash.xlsx_export',year=year,month=month)}}">تصدير كشف Excel</a><a class="btn secondary" href="{{url_for('cash.category_page')}}">إدارة بنود المصروفات</a></div></div>''',year=year,month=month,months=list(enumerate(MONTHS,1)),categories=categories,default_date=date(year,month,min(date.today().day,calendar.monthrange(year,month)[1])).isoformat())

@bp.route('/categories',methods=['GET','POST'])
def category_page():
    with cdb() as c:
        if request.method=='POST':
            name=s(request.form.get('name')).strip()
            if not name or len(name)>100:abort(400)
            c.execute('INSERT OR IGNORE INTO cash_categories(name) VALUES(?)',(name,))
            c.commit();flash('تم إضافة البند إن لم يكن مسجلًا من قبل.')
            return redirect(url_for('cash.category_page'))
        cats=c.execute('SELECT name FROM cash_categories ORDER BY name').fetchall()
    return page('دليل بنود الخزينة','''<div class="card"><p>أضف فئات مصروفات جديدة لاستعمالها في شاشة المصدر، مع الاحتفاظ بالفئات القديمة.</p><form method="post" class="fields"><div><label>اسم التصنيف الجديد</label><input name="name" required></div><button class="btn">إضافة بند</button></form></div><div class="card"><h2>البنود المتاحة</h2><div class="tablewrap"><table><thead><tr><th>اسم البند</th></tr></thead><tbody>{% for c in cats %}<tr><td>{{c.name}}</td></tr>{% endfor %}</tbody></table></div></div>''',cats=cats)

@bp.route('/detail/<int:entry_id>',methods=['GET','POST'])
def detail_page(entry_id):
    with cdb() as c:
        entry=c.execute('SELECT e.*,m.year,m.month FROM cash_entries e JOIN cash_months m ON m.id=e.month_id WHERE e.id=?',(entry_id,)).fetchone()
        if entry is None:abort(404)
        if request.method=='POST':
            action=request.form.get('action','add')
            if action=='delete':
                line_id=int(request.form.get('line_id') or 0)
                old=c.execute('SELECT * FROM cash_line_items WHERE id=? AND entry_id=?',(line_id,entry_id)).fetchone()
                if old:
                    c.execute('INSERT INTO cash_audit(action,record_id,old_value) VALUES(?,?,?)',('delete_item',entry_id,json.dumps(dict(old),ensure_ascii=False)))
                    c.execute('DELETE FROM cash_line_items WHERE id=?',(line_id,))
            elif action=='add':
                if advance_for_entry(c,entry_id):
                    flash('هذه الحركة تسليم عهدة؛ تُسجل المصروفات من تفاصيل العهدة وليس كأصناف مشتريات.')
                    return redirect(url_for('cash.detail_page',entry_id=entry_id))
                name=s(request.form.get('item_name')).strip()
                try:qty=float(request.form.get('quantity'));price=float(request.form.get('unit_price'))
                except(ValueError,TypeError):abort(400)
                if not name or len(name)>200 or qty<=0 or qty>1e9 or price<0 or price>1e12 or entry['cash_out']<=0:abort(400)
                c.execute('INSERT INTO cash_line_items(entry_id,item_name,quantity,unit,unit_price,category,notes) VALUES(?,?,?,?,?,?,?)',
                          (entry_id,name,qty,s(request.form.get('unit'))[:40],price,s(request.form.get('category'))[:100],s(request.form.get('notes'))[:500]))
                c.execute('INSERT INTO cash_audit(action,record_id,new_value) VALUES(?,?,?)',('add_item',entry_id,json.dumps({'item':name,'quantity':qty,'unit_price':price},ensure_ascii=False)))
            else:abort(400)
            c.commit();return redirect(url_for('cash.detail_page',entry_id=entry_id))
        lines=c.execute('SELECT *,ROUND(quantity*unit_price,2) amount FROM cash_line_items WHERE entry_id=? ORDER BY id',(entry_id,)).fetchall()
        categories=[r['name'] for r in c.execute('SELECT name FROM cash_categories WHERE active=1 ORDER BY name')]
        linked_advance=advance_for_entry(c,entry_id)
    total=round(sum(x['amount'] for x in lines),2)
    return page(('تفاصيل تسليم عهدة / مصروف رقم ' if linked_advance else 'تفاصيل مشتريات / مصروف رقم ')+str(entry_id),'''<div class="card"><p>التاريخ: <b>{{e.entry_date}}</b> · البيان: <b>{{e.description}}</b> · المورد / المستلم: <b>{{e.payee or 'غير محدد'}}</b></p>{% if linked_advance %}<div class="grid"><div class="stat"><span>المنصرف بالكشف (العهدة المسلّمة)</span><b>{{money(e.cash_out)}}</b></div><div class="stat"><span>مصروفات العهدة (معتمدة ومعلقة)</span><b>{{money(linked_advance.used)}}</b></div><div class="stat"><span>المبالغ المرتجعة</span><b>{{money(linked_advance.returned)}}</b></div><div class="stat"><span>المتبقي مع الموظف</span><b>{{money(linked_advance.remaining)}}</b></div></div><p class="muted">هذا المبلغ سُلّم كعهدة للموظف {{linked_advance.advance.employee_name}} ويُتابَع صرفه من تفاصيل العهدة أدناه، فلا يحتاج إلى تسجيل أصناف مشتريات هنا.</p>{% else %}<div class="grid"><div class="stat"><span>المنصرف بالكشف</span><b>{{money(e.cash_out)}}</b></div><div class="stat"><span>مجموع الأصناف المسجلة</span><b>{{money(total)}}</b></div><div class="stat"><span>الفرق المطلوب تفسيره</span><b class="{{'negative' if (e.cash_out-total)|abs>0.01 else ''}}">{{money(e.cash_out-total)}}</b></div></div><p class="muted">تفاصيل الأصناف تحليل للمصروف المسجل، ولا تُخصم مرة أخرى من الخزينة.</p>{% endif %}</div>
    {% if linked_advance %}<div class="card"><h2>تفاصيل عهدة الموظف – {{linked_advance.advance.employee_name}}</h2>
    <p class="muted">هذه المصروفات تفصيل للعهدة التي سبق خصمها من الخزينة الرئيسية، وليست حركات خصم جديدة.</p><div class="tablewrap"><table><tr><th>تاريخ الصرف</th><th>المستلم / المورد</th><th>البند</th><th>البيان</th><th>المبلغ</th><th>حالة الاعتماد</th></tr>{% for x in linked_advance.spending %}<tr><td>{{x.spend_date}}</td><td>{{x.payee}}</td><td>{{x.category}}</td><td>{{x.description}}</td><td>{{money(x.amount_cents/100)}}</td><td>{{'معتمد' if x.status=='approved' else ('معلق' if x.status=='pending' else 'مرفوض')}}</td></tr>{% else %}<tr><td colspan="6">لا توجد مصروفات مسجلة على العهدة.</td></tr>{% endfor %}</table></div><p><a class="btn secondary" href="{{url_for('allowances.detail',advance_id=linked_advance.advance.id)}}">فتح تفاصيل العهدة ومراجعتها</a></p></div>{% endif %}
    {% if not linked_advance %}<div class="card"><h2>إضافة صنف مشتريات</h2><form method="post" class="fields"><input type="hidden" name="action" value="add"><div><label>الصنف / ما تم شراؤه</label><input name="item_name" required></div><div><label>الكمية</label><input type="number" name="quantity" min="0.0001" step="any" value="1" required></div><div><label>الوحدة</label><input name="unit" value="قطعة"></div><div><label>سعر الوحدة</label><input type="number" name="unit_price" min="0" step="0.01" required></div><div><label>البند</label><input name="category" list="catlist" value="{{e.category}}"></div><div><label>ملاحظة</label><input name="notes"></div><div><button class="btn">إضافة إلى كشف التفاصيل</button></div></form><datalist id="catlist">{% for c in categories %}<option value="{{c}}">{% endfor %}</datalist></div>{% endif %}
    <div class="card">{% if lines or not linked_advance %}<h2>الأصناف المدخلة</h2>{% if linked_advance %}<p class="muted">أصناف سُجلت سابقًا على هذه الحركة، ولا تدخل في حساب العهدة.</p>{% endif %}<div class="tablewrap"><table><tr><th>الصنف</th><th>الكمية</th><th>سعر الوحدة</th><th>الإجمالي</th><th>البند</th><th>حذف</th></tr>{% for line in lines %}<tr><td>{{line.item_name}}</td><td>{{line.quantity}} {{line.unit}}</td><td>{{money(line.unit_price)}}</td><td>{{money(line.amount)}}</td><td>{{line.category}}</td><td><form method="post" onsubmit="return confirm('حذف الصنف؟')"><input type="hidden" name="action" value="delete"><input type="hidden" name="line_id" value="{{line.id}}"><button class="btn danger">حذف</button></form></td></tr>{% endfor %}</table></div>{% endif %}<div class="actions"><a class="btn" href="{{url_for('cash.ledger_page',year=e.year,month=e.month)}}">العودة إلى كشف الشهر</a><a class="btn secondary" href="{{url_for('cash.xlsx_export',year=e.year,month=e.month)}}">تصدير Excel</a></div></div>''',e=entry,lines=lines,total=total,categories=categories,money=fmoney,linked_advance=linked_advance)


@bp.route('/export.xlsx')
def xlsx_export():
    'Native Excel workbook: month ledger + item breakdown + category summary.'
    import zipfile
    from xml.sax.saxutils import escape
    year,month=validated_period()
    with cdb() as c:
        m=get_month(c,year,month)
        if m is None:abort(404)
        items,total_in,total_out,closing=ledger(c,m)
        details=c.execute('''SELECT li.*,e.entry_date,e.voucher,e.description,e.payee,e.id entry_id
           FROM cash_line_items li JOIN cash_entries e ON li.entry_id=e.id
           WHERE e.month_id=? ORDER BY e.id,li.id''',(m['id'],)).fetchall()
        advances=c.execute("""SELECT a.id,e.name,a.paid_date,a.amount_cents,a.voucher,a.note FROM staff_advances a JOIN employees e ON e.id=a.employee_id WHERE a.paid_date>=? AND a.paid_date<? ORDER BY a.paid_date,a.id""",(f'{year}-{month:02d}-01',f'{year+1}-01-01' if month==12 else f'{year}-{month+1:02d}-01')).fetchall()
        advance_spending=c.execute("""SELECT s.id,a.id advance_id,e.name,s.spend_date,s.payee,s.category,s.description,s.invoice,s.amount_cents,s.status,s.note FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id JOIN employees e ON e.id=a.employee_id WHERE s.spend_date>=? AND s.spend_date<? ORDER BY s.spend_date,s.id""",(f'{year}-{month:02d}-01',f'{year+1}-01-01' if month==12 else f'{year}-{month+1:02d}-01')).fetchall()
        reserve_movements=c.execute('SELECT * FROM reserve_entries WHERE date>=? AND date<? ORDER BY date,id',(f'{year}-{month:02d}-01',f'{year+1}-01-01' if month==12 else f'{year}-{month+1:02d}-01')).fetchall()
    headers=['التاريخ','رقم الإذن','البيان','التصنيف','المستلم / المورد','مصدر النقدية','طريقة الدفع','رقم الفاتورة','الوارد','المنصرف','الرصيد','الملاحظات','رقم الحركة']
    ledger_rows=[headers, ['','','رصيد أول المدة','','','','','',0,0,m['opening'],'','']]
    for x in items:
        e=x['entry']
        ledger_rows.append([e['entry_date'],e['voucher'],e['description'],e['category'],e['payee'],e['cash_source'],e['payment_method'],e['invoice_no'],e['cash_in'],e['cash_out'],x['balance'],e['note'],e['id']])
    ledger_rows.append(['','','إجمالي الشهر','','','','','',total_in,total_out,closing,'',''])
    detail_rows=[['رقم الحركة','التاريخ','رقم الإذن','المورد / المستلم','البيان','الصنف','الكمية','الوحدة','سعر الوحدة','الإجمالي','البند','ملاحظات']]
    for l in details:
        detail_rows.append([l['entry_id'],l['entry_date'],l['voucher'],l['payee'],l['description'],l['item_name'],l['quantity'],l['unit'],l['unit_price'],round(l['quantity']*l['unit_price'],2),l['category'],l['notes']])
    sums=defaultdict(float)
    for x in items:
        e=x['entry']
        if e['cash_out']:sums[e['category']]+=e['cash_out']
    summary_rows=[['بند المصروف','إجمالي المنصرف (جنيه)']]+[[k,round(v,2)] for k,v in sorted(sums.items(),key=lambda x:-x[1])]
    summary_rows.append(['إجمالي الوارد',total_in]);summary_rows.append(['إجمالي المنصرف',total_out]);summary_rows.append(['صافي الحركة',round(total_in-total_out,2)]);summary_rows.append(['الرصيد الختامي',closing])
    advance_rows=[['رقم العهدة','اسم الموظف','تاريخ التسليم','المبلغ المستلم','رقم الإذن','ملاحظات']]
    for a in advances:advance_rows.append([a['id'],a['name'],a['paid_date'],a['amount_cents']/100,a['voucher'],a['note']])
    spend_rows=[['رقم الحركة','رقم العهدة','اسم الموظف','تاريخ الصرف','المورد / المستلم','البند','البيان / المشتريات','رقم الفاتورة','القيمة','حالة الاعتماد','ملاحظات']]
    for x in advance_spending:spend_rows.append([x['id'],x['advance_id'],x['name'],x['spend_date'],x['payee'],x['category'],x['description'],x['invoice'],x['amount_cents']/100,x['status'],x['note']])
    reserve_rows=[['التاريخ','البيان','التصنيف','المتعامل','رقم الإذن','وارد المجنب','منصرف المجنب','الملاحظات']]
    for x in reserve_movements:reserve_rows.append([x['date'],x['description'],x['category'],x['counterparty'],x['voucher'],x['received_cents']/100,x['paid_cents']/100,x['note']])
    sheets=[('كشف الخزينة',ledger_rows),('تفاصيل المشتريات',detail_rows),('ملخص البنود',summary_rows),('تسليم العهد',advance_rows),('مصروفات العهد',spend_rows),('حركات المجنب',reserve_rows)]

    def col_name(n):
        q=''
        while n:
            n,r=divmod(n-1,26);q=chr(65+r)+q
        return q
    def sheet_xml(rows):
        cols=max(len(r) for r in rows)
        out=['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><dimension ref="A1:'+col_name(cols)+str(len(rows))+'"/><sheetViews><sheetView workbookViewId="0" rightToLeft="1"/></sheetViews>',
             '<cols>'+''.join(f'<col min="{i}" max="{i}" width="{31 if i in (3,4,5,6) else 18}" customWidth="1"/>' for i in range(1,cols+1))+'</cols><sheetData>']
        for rix,row in enumerate(rows,1):
            out.append(f'<row r="{rix}">')
            for cix,val in enumerate(row,1):
                if val is None:continue
                cell=f'{col_name(cix)}{rix}'
                style=' s="1"' if rix==1 else (' s="2"' if isinstance(val,(float,int)) and not isinstance(val,bool) else '')
                if isinstance(val,(int,float)) and not isinstance(val,bool):
                    out.append(f'<c r="{cell}"{style}><v>{val}</v></c>')
                else:
                    out.append(f'<c r="{cell}" t="inlineStr"{style}><is><t>{escape(str(val))}</t></is></c>')
            out.append('</row>')
        out.append('</sheetData><autoFilter ref="A1:'+col_name(cols)+str(len(rows))+'"/></worksheet>')
        return ''.join(out)
    content_types='''<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'''+''.join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1,len(sheets)+1))+'</Types>'
    workbook='''<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'''+''.join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i,(name,_) in enumerate(sheets,1))+'</sheets></workbook>'
    styles='''<?xml version="1.0" encoding="UTF-8"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Arial"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Arial"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF071F83"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs></styleSheet>'''
    blob=io.BytesIO()
    with zipfile.ZipFile(blob,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml',content_types)
        z.writestr('_rels/.rels','''<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>''')
        z.writestr('xl/workbook.xml',workbook)
        z.writestr('xl/_rels/workbook.xml.rels','''<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'''+''.join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1,len(sheets)+1))+f'''<Relationship Id="rId{len(sheets)+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>''')
        z.writestr('xl/styles.xml',styles)
        for i,(_,rows) in enumerate(sheets,1):z.writestr(f'xl/worksheets/sheet{i}.xml',sheet_xml(rows))
    return Response(blob.getvalue(),mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers={'Content-Disposition':f'attachment; filename=SMART_PettyCash_{year}_{month:02d}.xlsx'})
