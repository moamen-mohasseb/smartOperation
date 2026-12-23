import os, sqlite3, json, re, uuid, calendar, threading, time, secrets, hmac
from contextlib import contextmanager
from datetime import datetime, date, timedelta
from pathlib import Path
from decimal import Decimal, InvalidOperation
from functools import wraps
from flask import Flask, request, render_template, jsonify, send_file, redirect, url_for, flash, Response, session, stream_with_context
from werkzeug.utils import secure_filename
from openpyxl import load_workbook, Workbook
from openpyxl.drawing.image import Image as ExcelImage
from io import BytesIO
from werkzeug.exceptions import HTTPException

BASE=Path(__file__).resolve().parent
DB=Path(os.getenv('MILLS_DB',str(BASE.parent/'smart.db')))
DB.parent.mkdir(parents=True,exist_ok=True)
(BASE/'data').mkdir(parents=True,exist_ok=True)  # uploads/temp files land here; must exist even on a fresh checkout
app=Flask(__name__)
app.secret_key=os.getenv('SECRET_KEY','local-development-change-me')
# Keep Mills filters (month/region) in a separate cookie from SMART login.
# Without this, the Mills response overwrites SMART's 'session' cookie,
# causing a 403 on the next /mills-analytics/uploads request.
app.config.update(SESSION_COOKIE_NAME='mills_filters',
                  SESSION_COOKIE_PATH='/mills-analytics',
                  SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Lax')
app.config['MAX_CONTENT_LENGTH']=int(os.getenv('MAX_UPLOAD_MB','80'))*1024*1024

@contextmanager
def conn():
 """Short-lived connection: commit/rollback AND close it (unlike sqlite3's with)."""
 c=sqlite3.connect(str(DB),timeout=10)
 try:
  c.row_factory=sqlite3.Row
  c.execute('PRAGMA busy_timeout=10000')
  c.execute('PRAGMA foreign_keys=ON')
  # Do NOT set journal_mode on every request. It may require an exclusive
  # database lock even for a read-only dashboard request.
  yield c
  c.commit()
 except BaseException:
  c.rollback()
  raise
 finally:
  c.close()

def db_write_with_retry(action, attempts=6):
 """Reopen and retry the entire short write transaction if SQLite is busy."""
 for attempt in range(attempts):
  try:
   with conn() as c:
    return action(c)
  except sqlite3.OperationalError as exc:
   if ('locked' not in str(exc).lower() and 'busy' not in str(exc).lower()) or attempt==attempts-1:
    raise
   time.sleep(min(0.3 * (attempt+1), 2))

def enable_wal():
 """Configure WAL once at start, not for every connection."""
 with sqlite3.connect(str(DB),timeout=15) as c:
  c.execute('PRAGMA busy_timeout=15000')
  c.execute('PRAGMA journal_mode=WAL')
  c.execute('PRAGMA synchronous=NORMAL')

def init_db():
 enable_wal()
 with conn() as c:
  c.executescript('''CREATE TABLE IF NOT EXISTS mills_profile(terminal_id TEXT PRIMARY KEY,mill_name TEXT NOT NULL,region TEXT DEFAULT '',status TEXT DEFAULT 'نشط',created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS upload_batches(id TEXT PRIMARY KEY,file_name TEXT,kind TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,inserted INTEGER DEFAULT 0,skipped INTEGER DEFAULT 0,unknown INTEGER DEFAULT 0,errors TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS mill_transactions(id INTEGER PRIMARY KEY AUTOINCREMENT,transaction_key TEXT NOT NULL UNIQUE,terminal_id TEXT NOT NULL REFERENCES mills_profile(terminal_id),masked_pan TEXT NOT NULL,transaction_date TEXT NOT NULL,transaction_day TEXT NOT NULL,amount_cents INTEGER NOT NULL,transaction_status TEXT NOT NULL,upload_batch_id TEXT,refnum TEXT,msgtype TEXT,entity_id TEXT,local_time TEXT,cardproduct TEXT,issuer TEXT,pcode TEXT,address1 TEXT,source_row INTEGER,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT,batch_id TEXT,source_row INTEGER,terminal_id TEXT,reason TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS mills_settings(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS import_issues(id INTEGER PRIMARY KEY AUTOINCREMENT,batch_id TEXT NOT NULL,source_row INTEGER,issue_type TEXT NOT NULL,field_name TEXT,field_value TEXT,terminal_id TEXT,reason TEXT NOT NULL,original_row TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS ix_import_issues_batch ON import_issues(batch_id,id);
CREATE INDEX IF NOT EXISTS ix_mills_region ON mills_profile(region,terminal_id);
CREATE INDEX IF NOT EXISTS ix_tx_day ON mill_transactions(transaction_day);
CREATE INDEX IF NOT EXISTS ix_tx_term_day ON mill_transactions(terminal_id,transaction_day);
CREATE INDEX IF NOT EXISTS ix_tx_pan ON mill_transactions(masked_pan);
CREATE INDEX IF NOT EXISTS ix_tx_pan_status_day ON mill_transactions(masked_pan,transaction_status,transaction_day);
CREATE INDEX IF NOT EXISTS ix_tx_alert ON mill_transactions(terminal_id,masked_pan,transaction_day,amount_cents);
CREATE INDEX IF NOT EXISTS ix_tx_batch ON mill_transactions(upload_batch_id);
''')
  c.execute("""CREATE TABLE IF NOT EXISTS import_jobs (id TEXT PRIMARY KEY, filename TEXT, kind TEXT, sheet TEXT, status TEXT NOT NULL, processed INTEGER DEFAULT 0, total INTEGER DEFAULT 0, inserted INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0, issue_count INTEGER DEFAULT 0, error_message TEXT DEFAULT '', started_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT)""")
  c.execute("CREATE INDEX IF NOT EXISTS ix_import_jobs_status ON import_jobs(status)")
  c.execute("UPDATE import_jobs SET status='interrupted',error_message='توقفت المهمة نتيجة إغلاق البرنامج. يرجى إعادة رفع الملف' WHERE status IN ('running','queued')")
  seed_extra_mills(c)
  c.execute("INSERT OR IGNORE INTO mills_settings(key,value) VALUES('duplicate_window','day')")

EXTRA_MILLS = [
 ('CO000311','كفرالشيخ'),('CO000306','كفرالشيخ'),('CO000312','كفرالشيخ'),
 ('CO000295','القليوبية'),('CO000309','كفرالشيخ'),('CO000299','المنوفية'),
 ('CO000308','كفرالشيخ'),('CO000297','المنوفية'),('CO000294','القليوبية'),
 ('CO000304','المنوفية'),('CO000301','المنوفية'),('CO000300','المنوفية'),
 ('CO000307','كفرالشيخ'),('CO000317','الأسماعيلية'),('CO000318','الأسماعيلية'),
 ('CO000313','كفرالشيخ'),('CO000296','المنوفية'),('CO000316','الأسماعيلية'),
 ('CO000303','المنوفية'),('CO000302','المنوفية'),('CO000026','البحيرة'),
 ('CO000314','المنيا'),('CO000319','بورسعيد')]

def seed_extra_mills(c):
 for term, region in EXTRA_MILLS:
  c.execute('INSERT OR IGNORE INTO mills_profile(terminal_id,mill_name,region) VALUES(?,?,?)',
            (term,'مجهول - '+region,region))

def clean(v): return str(v).strip() if v is not None else ''
def money(v):
 try: return int((Decimal(str(v).replace(',','').strip())*100).quantize(Decimal('1')))
 except (InvalidOperation,TypeError): raise ValueError('مبلغ غير صالح')
def dt(v):
 if isinstance(v,(int,float)) and not isinstance(v,bool):
  # Excel date serials, including numerically formatted date columns.
  if 1 <= float(v) <= 2958465: return (datetime(1899,12,30)+timedelta(days=float(v))).strftime('%Y-%m-%d')
 if isinstance(v,datetime): return v.strftime('%Y-%m-%d')
 if isinstance(v,date): return v.isoformat()
 s=clean(v)
 if re.fullmatch(r'\d{5}(?:\.\d+)?',s): return (datetime(1899,12,30)+timedelta(days=float(s))).strftime('%Y-%m-%d')
 for fmt in ('%Y-%m-%d','%d/%m/%Y','%m/%d/%Y','%Y-%m-%d %H:%M:%S'):
  try:return datetime.strptime(s,fmt).strftime('%Y-%m-%d')
  except ValueError: pass
 raise ValueError('تاريخ غير صالح: '+s)
def time_str(v):
 s=clean(v)
 if isinstance(v,datetime):return v.strftime('%H:%M:%S')
 if hasattr(v,'strftime'):return v.strftime('%H:%M:%S')
 try:return datetime.strptime(s,'%H:%M:%S').strftime('%H:%M:%S')
 except ValueError:return '00:00:00'
def xlsx_rows(path,sheet):
 w=load_workbook(path,read_only=True,data_only=True)
 try:
  if sheet not in w.sheetnames:raise ValueError('الشيت غير موجود: '+sheet)
  yield from w[sheet].iter_rows(values_only=True)
 finally:w.close()
# Accepted aliases; extra columns are ignored. Only core fields must be populated.
COLUMN_ALIASES = {
 'TERMID': ('TERMID','TERMINAL','TERMINAL_ID','TERMINAL ID','رقم الجهاز','رقم الماكينة'),
 'MASK_PAN': ('MASK_PAN','MASKED_PAN','MASK PAN','MASKED PAN','رقم البطاقة المقنع','البطاقة'),
 'TRANDATE': ('TRANDATE','TRAN_DATE','TRANSACTION_DATE','TRANSACTION DATE','تاريخ العملية','التاريخ'),
 '8': ('8','AMOUNT','TRAN_AMOUNT','TRANSACTION_AMOUNT','TRANSACTION AMOUNT','المبلغ','القيمة'),
 'REFNUM': ('REFNUM','REFERENCE','REFERENCE_NUMBER','RRN','رقم المرجع'),
 'RESPCODE': ('RESPCODE','RESPONSE_CODE','RESPONSE CODE','كود الاستجابة'),
 'LOCAL_TIME': ('LOCAL_TIME','TRAN_TIME','TIME','وقت العملية'),
 'MSGTYPE': ('MSGTYPE','MESSAGE_TYPE'), 'PCODE': ('PCODE','PROCESSING_CODE'),
 'ENTITYID': ('ENTITYID','ENTITY_ID'), 'CARDPRODUCT': ('CARDPRODUCT','CARD_PRODUCT'),
 'ISSUER': ('ISSUER',), 'ADDRESS1': ('ADDRESS1','ADDRESS'),
 'MILL_NAME': ('MILL_NAME','MILL NAME','اسم التاجر/ القانونى','اسم المطحن','المطحن'),
 'REGION': ('REGION','المحافظة','المحافظه'),
}
def normalized_header(value):
 return re.sub(r'[\s_\-]+','',clean(value).strip().casefold())
def column_mapping(header):
 normalized={normalized_header(x):i for i,x in enumerate(header) if clean(x)}
 return {field:next((normalized[normalized_header(alias)] for alias in aliases if normalized_header(alias) in normalized),None) for field,aliases in COLUMN_ALIASES.items()}
def mapped_value(row,cols,field):
 idx=cols.get(field)
 return row[idx] if idx is not None and idx<len(row) else None
def validate_core_columns(cols,kind='transactions'):
 required=('TERMID','TRANDATE','8','MASK_PAN') if kind=='transactions' else ('TERMID',)
 absent=[field for field in required if cols.get(field) is None]
 if absent:
  raise ValueError('أعمدة أساسية مفقودة ولا يمكن استيراد الملف بأمان: '+', '.join(absent))

def import_mills(path,sheet='MillsData'):
 it=iter(xlsx_rows(path,sheet))
 try: cols=column_mapping(next(it))
 except StopIteration:raise ValueError('شيت فارغ')
 validate_core_columns(cols,'mills')
 total=0;skipped=0;buffer=[]
 sql="""INSERT INTO mills_profile(terminal_id,mill_name,region) VALUES(?,?,?)
   ON CONFLICT(terminal_id) DO UPDATE SET
    mill_name=CASE WHEN ?<>'' THEN ? ELSE mills_profile.mill_name END,
    region=CASE WHEN ?<>'' THEN ? ELSE mills_profile.region END"""
 def flush_mills():
  if not buffer:return
  db_write_with_retry(lambda c: c.executemany(sql,buffer))
  buffer.clear()
 for row in it:
  term=clean(mapped_value(row,cols,'TERMID'))
  if not term:skipped+=1;continue
  name=clean(mapped_value(row,cols,'MILL_NAME'))
  region=clean(mapped_value(row,cols,'REGION'))
  buffer.append((term,name or term,region,name,name,region,region))
  total+=1
  if len(buffer)>=200:flush_mills()
 flush_mills()
 return {'inserted_or_updated':total,'skipped':skipped}
def import_transactions(path,sheet='MillTRans',filename=None):
 it=iter(xlsx_rows(path,sheet));cols=column_mapping(next(it))
 validate_core_columns(cols)
 def val(row,name):return mapped_value(row,cols,name)
 bid=str(uuid.uuid4());inserted=skipped=unknown=0;errors=[];issue_count=0
 with conn() as c:
  known={r[0] for r in c.execute('SELECT terminal_id FROM mills_profile')}
  c.execute('INSERT INTO upload_batches(id,file_name,kind) VALUES(?,?,?)',(bid,filename or Path(path).name,'transactions'))
  buffer=[];audit=[];issues=[]
  def add_issue(nr,row,typ,field,field_value,term,reason):
   nonlocal issue_count
   issue_count+=1
   issues.append((bid,nr,typ,field,clean(field_value),term,reason,json.dumps([str(v) if v is not None else "" for v in row],ensure_ascii=False,default=str)))
   if len(issues)>=500:
    c.executemany("INSERT INTO import_issues(batch_id,source_row,issue_type,field_name,field_value,terminal_id,reason,original_row) VALUES(?,?,?,?,?,?,?,?)",issues)
    issues.clear()
  for nr,row in enumerate(it,start=2):
   if not any(v is not None for v in row):continue
   term=clean(val(row,'TERMID'))
   if term not in known:
    unknown+=1;audit.append((bid,nr,term,'Terminal غير موجود في بيانات المطاحن'))
    add_issue(nr,row,'جهاز غير معروف','TERMID',term,term,'رقم الجهاز غير مسجل في بيانات المطاحن')
    continue
   try:
    pan=clean(val(row,'MASK_PAN'));day=dt(val(row,'TRANDATE'));cents=money(val(row,'8'))
    if not pan:raise ValueError('رقم البطاقة فارغ')
    tim=time_str(val(row,'LOCAL_TIME'));ref=clean(val(row,'REFNUM'))
    # Identical file rows (same reference / raw fields) are idempotent across uploads.
    # Distinct bank reference numbers retain both transactions for duplicate detection.
    key='|'.join([term,pan,day,tim,str(cents),ref,clean(val(row,'MSGTYPE')),clean(val(row,'PCODE'))])
    code=clean(val(row,'RESPCODE'))
    status='Success' if code in ('0','00') else ('Declined' if code else 'Unknown')
    buffer.append((key,term,pan,day+' '+tim,day,cents,status,bid,ref,clean(val(row,'MSGTYPE')),clean(val(row,'ENTITYID')),tim,clean(val(row,'CARDPRODUCT')),clean(val(row,'ISSUER')),clean(val(row,'PCODE')),clean(val(row,'ADDRESS1')),nr))
   except Exception as e:
    skipped+=1
    if len(errors)<20:errors.append(f'صف {nr}: {e}')
    reason=str(e); field='MASK_PAN' if 'البطاقة' in reason else ('TRANDATE' if 'تاريخ' in reason else ('8' if 'مبلغ' in reason else 'غير محدد'))
    add_issue(nr,row,'بيانات غير صالحة',field,val(row,field) if field!='غير محدد' else '',term,reason)
   if len(buffer)>=2000:
    before=c.total_changes
    c.executemany('''INSERT OR IGNORE INTO mill_transactions(transaction_key,terminal_id,masked_pan,transaction_date,transaction_day,amount_cents,transaction_status,upload_batch_id,refnum,msgtype,entity_id,local_time,cardproduct,issuer,pcode,address1,source_row) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',buffer)
    n=c.total_changes-before;inserted+=n;skipped+=len(buffer)-n;buffer.clear()
   if len(audit)>=1000:c.executemany('INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)',audit);audit.clear()
  if buffer:
   before=c.total_changes;c.executemany('''INSERT OR IGNORE INTO mill_transactions(transaction_key,terminal_id,masked_pan,transaction_date,transaction_day,amount_cents,transaction_status,upload_batch_id,refnum,msgtype,entity_id,local_time,cardproduct,issuer,pcode,address1,source_row) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',buffer)
   n=c.total_changes-before;inserted+=n;skipped+=len(buffer)-n
  if issues:c.executemany("INSERT INTO import_issues(batch_id,source_row,issue_type,field_name,field_value,terminal_id,reason,original_row) VALUES(?,?,?,?,?,?,?,?)",issues)
  if audit:c.executemany('INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)',audit)
  c.execute('UPDATE upload_batches SET inserted=?,skipped=?,unknown=?,errors=? WHERE id=?',(inserted,skipped,unknown,'\n'.join(errors),bid))
 return {'batch_id':bid,'inserted':inserted,'skipped':skipped,'unknown':unknown,'issue_count':issue_count,'errors':errors}

DEFAULT_REGION='الأقصر'
def is_luxor_staff():
 # SMART_LUXOR_STAFF_MILLS_V1: trusted by protected WSGI middleware only.
 return request.environ.get('smart.role') == 'staff'

def can(perm):
 # SMART_MILLS_MANAGER_V1: role/perms are set only by the trusted SMART middleware.
 role=request.environ.get('smart.role')
 if role=='manager':return True
 return role=='mills_manager' and perm in (request.environ.get('smart.perms') or '').split(',')

def deny():
 return ('ليست لديك صلاحية لتنفيذ هذا الإجراء',403)

def current_region():
 if is_luxor_staff():
  return 'الأقصر'
 return session.get('selected_region', 'الكل' if request.environ.get('smart.role')=='mills_manager' else DEFAULT_REGION)

def selected_month():
 value=session.get('selected_month', date.today().strftime('%Y-%m'))
 return value if re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',value) else date.today().strftime('%Y-%m')

def month_range():
 month=selected_month()
 year,mon=map(int,month.split('-'))
 start=f'{month}-01'
 end=f'{month}-{calendar.monthrange(year,mon)[1]:02d}'
 # For the current month, end at the last reported date (never beyond today).
 if month==date.today().strftime('%Y-%m'):
  rf,ra=region_filter()
  where=' WHERE t.transaction_day>=? AND t.transaction_day<=?'+(' AND '+rf if rf else '')
  with conn() as c:
   last=c.execute('SELECT MAX(t.transaction_day) FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id'+where,[start,min(end,date.today().isoformat())]+ra).fetchone()[0]
  end=last or min(end,date.today().isoformat())
 return start,end

@app.route('/select-month',methods=['POST'])
def select_month():
 month=request.form.get('month','')
 if re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',month):session['selected_month']=month
 destination=request.form.get('next','/')
 if not destination.startswith('/') or destination.startswith('//'):destination='/'
 if not destination.startswith(request.script_root+'/') and request.script_root:
  destination=request.script_root+destination
 return redirect(destination)

@app.context_processor
def region_context():
 with conn() as c:
  regions=[r[0] for r in c.execute("SELECT DISTINCT region FROM mills_profile WHERE trim(region)<>'' ORDER BY region")]
 return {'selected_region':current_region(),'available_regions':(['الأقصر'] if is_luxor_staff() else regions),'selected_month':selected_month(),'month_start':month_range()[0],'month_end':month_range()[1],'is_luxor_staff':is_luxor_staff(),'can_add':can('mills_add'),'can_delete':can('mills_delete'),'can_settings':can('mills_settings'),'smart_nav':json.loads(request.environ.get('smart.nav') or '[]'),'current_path':request.path}

@app.route('/select-region',methods=['POST'])
def select_region():
 region=request.form.get('region',DEFAULT_REGION).strip()
 with conn() as c:
  valid=region=='الكل' or c.execute('SELECT 1 FROM mills_profile WHERE region=? LIMIT 1',(region,)).fetchone()
 if valid: session['selected_region']=region
 # Only redirect to a local path to avoid open redirects
 destination=request.form.get('next','/')
 if not destination.startswith('/') or destination.startswith('//'):destination='/'
 if not destination.startswith(request.script_root+'/') and request.script_root:
  destination=request.script_root+destination
 return redirect(destination)

def region_filter(alias='m'):
 region=current_region()
 return ('',[]) if region=='الكل' else (f'{alias}.region=?',[region])

def append_where(where,fragment):
 if not fragment:return where
 return where+(' AND ' if where else ' WHERE ')+fragment

def params():
 a=request.args
 start,end=month_range()
 return {'date_from':max(start,a.get('date_from') or start),'date_to':min(end,a.get('date_to') or end),'terminal':a.get('terminal','').strip(),'pan':a.get('pan','').strip(),'status':a.get('status',''),'amount_min':a.get('amount_min',''),'amount_max':a.get('amount_max',''),'search':a.get('search','').strip()}
def conditions(p,alias='t'):
 w=[];a=[]
 for k,col,op in [('date_from','transaction_day','>='),('date_to','transaction_day','<='),('status','transaction_status','=')]:
  if p.get(k):w.append(f'{alias}.{col} {op} ?');a.append(p[k])
 if p.get('terminal'):w.append(f'{alias}.terminal_id LIKE ?');a.append('%'+p['terminal']+'%')
 if p.get('pan'):w.append(f'{alias}.masked_pan LIKE ?');a.append('%'+p['pan']+'%')
 if p.get('search'):w.append(f'(m.mill_name LIKE ? OR m.region LIKE ? OR t.refnum LIKE ?)');a.extend(['%'+p['search']+'%']*3)
 for k,op in [('amount_min','>='),('amount_max','<=')]:
  if p.get(k):w.append(f'{alias}.amount_cents {op} ?');a.append(money(p[k]))
 return (' WHERE '+' AND '.join(w) if w else ''),a

def duplicate_sql(window='day',region=None,start=None,end=None):
 bucket={'day':'t.transaction_day','exact':'t.transaction_date','5min':"substr(t.transaction_date,1,14) || printf('%02d', (CAST(substr(t.transaction_date,15,2) AS INTEGER)/5)*5)"}.get(window,'t.transaction_day')
 start=start or month_range()[0]
 end=end or month_range()[1]
 # Date limits belong INSIDE grouping; only transactions in the chosen month may create a duplicate group.
 return f'''SELECT t.terminal_id,t.masked_pan,{bucket} AS window_key,t.amount_cents,COUNT(*) AS copies,MIN(t.transaction_date) AS first_at,MAX(t.transaction_date) AS last_at FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id WHERE t.transaction_day BETWEEN '{start}' AND '{end}' {"AND m.region=?" if region and region!='الكل' else ''} GROUP BY t.terminal_id,t.masked_pan,window_key,t.amount_cents HAVING COUNT(*)>1'''

@app.route('/health')
def health():
 return jsonify({'status':'ok'}),200

def cards_analytics(c, start, end, region):
 """Count a card once daily; new means no earlier successful activity anywhere."""
 # Group the first *successful* transaction per PAN globally; scoped output only after this.
 rfilter = '' if region == 'الكل' else 'AND m.region=?'
 arg = [start,end] + ([] if region == 'الكل' else [region])
 first_cte = """WITH first_seen AS (
   SELECT masked_pan, MIN(transaction_day) first_day
   FROM mill_transactions
   WHERE transaction_status='Success' AND masked_pan<>''
   GROUP BY masked_pan
 ), daily_cards AS (
   SELECT t.transaction_day day, t.masked_pan pan, f.first_day first_day
   FROM mill_transactions t
   JOIN mills_profile m ON m.terminal_id=t.terminal_id
   JOIN first_seen f ON f.masked_pan=t.masked_pan
   WHERE t.transaction_status='Success' AND t.masked_pan<>''
     AND t.transaction_day BETWEEN ? AND ? """+rfilter+"""
   GROUP BY t.transaction_day,t.masked_pan
 ) """
 rows=[dict(x) for x in c.execute(first_cte+""" SELECT day,COUNT(*) unique_cards,
   SUM(CASE WHEN day=first_day THEN 1 ELSE 0 END) first_use_cards
   FROM daily_cards GROUP BY day ORDER BY day""",arg)]
 monthly=c.execute(first_cte+""" SELECT COUNT(DISTINCT pan) cards_in_month,
   COUNT(DISTINCT CASE WHEN first_day BETWEEN ? AND ? THEN pan END) new_cards
   FROM daily_cards""",arg+[start,end]).fetchone()
 return rows, dict(monthly)

def month_comparison(c,region,start,end,n=6):
 """Sales / operations / distinct cards for the SAME day range (1..D) of this month and the previous months."""
 y,m=int(start[:4]),int(start[5:7]);dday=int(end[8:10])
 rf='' if region=='الكل' else ' AND m.region=?';ra=[] if region=='الكل' else [region]
 def q(a,b):
  return dict(c.execute("SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) cents,COUNT(DISTINCT CASE WHEN t.masked_pan<>'' THEN t.masked_pan END) cards,COUNT(DISTINCT t.terminal_id) mills FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id WHERE t.transaction_status='Success' AND t.transaction_day BETWEEN ? AND ?"+rf,[a,b]+ra).fetchone())
 rows=[]
 for k in range(n):
  yy,mm=y,m-k
  while mm<=0:mm+=12;yy-=1
  last=calendar.monthrange(yy,mm)[1];a=f'{yy}-{mm:02d}-01';b=f'{yy}-{mm:02d}-{min(dday,last):02d}'
  row=q(a,b);row.update(month=f'{yy}-{mm:02d}',start=a,end=b)
  row['full']=None if k==0 else (row if min(dday,last)>=last else q(a,f'{yy}-{mm:02d}-{last:02d}'))
  rows.append(row)
 cur=rows[0]['cents']
 for r in rows:r['pct']=None if r is rows[0] or not r['cents'] else round(100.0*(cur-r['cents'])/r['cents'],1)
 return rows

def province_ranking(c,start,end):
 """National successful transaction totals, one row for each registered region."""
 return [dict(r) for r in c.execute("""
   SELECT m.region,COUNT(t.id) operations,
   COALESCE(SUM(t.amount_cents),0) sales_cents,
   COUNT(DISTINCT t.terminal_id) active_mills
   FROM mills_profile m LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id
     AND t.transaction_day BETWEEN ? AND ? AND t.transaction_status='Success'
   GROUP BY m.region ORDER BY sales_cents DESC, operations DESC,m.region
 """,[start,end])]

@app.route('/')
def dashboard():
 region=current_region(); filt,ra=region_filter()
 start,end=month_range()
 base=' WHERE t.transaction_day BETWEEN ? AND ?'+(' AND '+filt if filt else '')
 args=[start,end]+ra
 with conn() as c:
  totals=c.execute('SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) amount,COUNT(DISTINCT t.terminal_id) mills FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base+" AND t.transaction_status='Success'",args).fetchone()
  last=c.execute('SELECT MAX(t.transaction_day) FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base,args).fetchone()[0]
  today=c.execute('SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) amount,COUNT(DISTINCT t.terminal_id) mills FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base+" AND t.transaction_status='Success' AND t.transaction_day=?",args+[last]).fetchone() if last else {'n':0,'amount':0,'mills':0}
  monthly=totals
  window=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
  alerts=c.execute('SELECT COUNT(*) AS n,COALESCE(SUM(copies-1),0) extra FROM ('+duplicate_sql(window,region,start,end)+')',ra).fetchone()
  daily=[dict(r) for r in c.execute('SELECT t.transaction_day day,COUNT(*) n,ROUND(SUM(t.amount_cents)/100.0,2) amount FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base+" AND t.transaction_status='Success'"+' GROUP BY t.transaction_day ORDER BY t.transaction_day',args)]
  top=[dict(r) for r in c.execute('SELECT m.mill_name name,t.terminal_id terminal,COUNT(*) n,ROUND(SUM(t.amount_cents)/100.0,2) amount FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base+" AND t.transaction_status='Success'"+' GROUP BY t.terminal_id ORDER BY SUM(t.amount_cents) DESC LIMIT 10',args)]
  status=[dict(r) for r in c.execute('SELECT t.transaction_status name,COUNT(*) n FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base+' GROUP BY t.transaction_status',args)]
  hours=[dict(r) for r in c.execute('SELECT substr(t.local_time,1,2) hour,COUNT(*) n FROM mills_profile m JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+base+' GROUP BY substr(t.local_time,1,2) ORDER BY hour',args)]
  mw,margs=region_filter('m')
  mills=c.execute('SELECT COUNT(*) FROM mills_profile m'+(' WHERE '+mw if mw else ''),margs).fetchone()[0]
  # Filter the LEFT JOIN inside ON so mills with zero transactions still appear.
  mill_detail=[dict(r) for r in c.execute('''
   SELECT m.terminal_id, m.mill_name, m.region,
          COUNT(t.id) AS operations, COALESCE(SUM(t.amount_cents),0) AS sales_cents,
          MAX(t.transaction_day) AS last_day
   FROM mills_profile m
   LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id
       AND t.transaction_day BETWEEN ? AND ? AND t.transaction_status='Success'
   '''+(' WHERE '+mw if mw else '')+'''
   GROUP BY m.terminal_id,m.mill_name,m.region
   ORDER BY sales_cents DESC, operations DESC, m.mill_name, m.terminal_id
  ''',[start,end]+margs)]
  mill_summary={'operations':sum(x['operations'] for x in mill_detail),'sales_cents':sum(x['sales_cents'] for x in mill_detail)}
  card_daily, card_summary=cards_analytics(c,start,end,region)
  province_rank=[] if is_luxor_staff() else province_ranking(c,start,end)
  month_cmp=month_comparison(c,region,start,end)
 return render_template('dashboard.html',month_cmp=month_cmp,dday=int(end[8:10]),totals=totals,today=today,monthly=monthly,last=last,alerts=alerts,top=top,daily=daily,status=status,hours=hours,mills=mills,window=window,mill_detail=mill_detail,mill_summary=mill_summary,card_daily=card_daily,card_summary=card_summary,province_rank=province_rank)

@app.route('/export/cards-daily.xlsx')
def export_cards_daily():
 start,end=month_range()
 with conn() as c:
  daily,summary=cards_analytics(c,start,end,current_region())
 wb=Workbook();ws=wb.active;ws.title='البطاقات يوميا'
 ws.append(['Smart Digital Services - تقرير البطاقات المصروفة يوميًا'])
 ws.append(['المحافظة',current_region(),'الشهر',selected_month()])
 ws.append(['من',start,'إلى',end]);ws.append([])
 ws.append(['التاريخ','البطاقات المختلفة المصروفة','البطاقات المستخدمة لأول مرة نهائيا'])
 for r in daily: ws.append([r['day'],r['unique_cards'],r['first_use_cards']])
 ws.append(['إجمالي الشهر (بطاقات فريدة وليس جمع الأيام)',summary['cards_in_month'],summary['new_cards']])
 ws.freeze_panes='A6'
 for col,width in {'A':43,'B':32,'C':40}.items():ws.column_dimensions[col].width=width
 from openpyxl.styles import Font,PatternFill
 for cell in ws[5]:
  cell.font=Font(bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='123C77')
 for cell in ws[ws.max_row]:cell.font=Font(bold=True)
 try:ws.add_image(ExcelImage(str(BASE/'static'/'smart-logo.png')),'E1')
 except Exception:pass
 output=BytesIO();wb.save(output);output.seek(0)
 return send_file(output,as_attachment=True,download_name='cards_daily_'+selected_month()+'.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/export/provinces-monthly.xlsx')
def export_provinces_monthly():
 start,end=month_range()
 with conn() as c:rows=province_ranking(c,start,end)
 wb=Workbook();ws=wb.active;ws.title='ترتيب المحافظات'
 ws.append(['Smart Digital Services - ترتيب صرف المحافظات'])
 ws.append(['الفترة',start,end]);ws.append([])
 ws.append(['الترتيب','المحافظة','عدد العمليات الناجحة','إجمالي الصرف (جنيه)','مطاحن نشطة'])
 for i,r in enumerate(rows,1):ws.append([i,r['region'],r['operations'],r['sales_cents']/100,r['active_mills']]);ws.cell(ws.max_row,4).number_format='#,##0.00'
 ws.freeze_panes='A5'
 for col,width in {'A':15,'B':28,'C':26,'D':30,'E':22}.items():ws.column_dimensions[col].width=width
 from openpyxl.styles import Font,PatternFill
 for cell in ws[4]:cell.font=Font(bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='123C77')
 try:ws.add_image(ExcelImage(str(BASE/'static'/'smart-logo.png')),'G1')
 except Exception:pass
 output=BytesIO();wb.save(output);output.seek(0)
 return send_file(output,as_attachment=True,download_name='provinces_monthly_'+selected_month()+'.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/export/mills-monthly.xlsx')
def export_mills_monthly():
 start,end=month_range();mw,margs=region_filter('m')
 with conn() as c:
  rows=c.execute('''SELECT m.region,m.mill_name,m.terminal_id,COUNT(t.id) AS operations,
      COALESCE(SUM(t.amount_cents),0) AS sales_cents, MAX(t.transaction_day) AS last_day
    FROM mills_profile m LEFT JOIN mill_transactions t
       ON t.terminal_id=m.terminal_id AND t.transaction_day BETWEEN ? AND ?
       AND t.transaction_status='Success'
    '''+(' WHERE '+mw if mw else '')+''' GROUP BY m.terminal_id,m.mill_name,m.region
    ORDER BY sales_cents DESC,operations DESC,m.mill_name,m.terminal_id''',[start,end]+margs).fetchall()
 wb=Workbook();ws=wb.active;ws.title='مبيعات المطاحن'
 ws.append(['Smart Digital Services - تقرير المبيعات الشهرية للمطاحن'])
 ws.append(['المحافظة',current_region(),'الشهر',selected_month()])
 ws.append(['بداية الفترة',start,'نهاية الفترة',end]);ws.append([])
 ws.append(['المحافظة','اسم المطحن','رقم الجهاز','عدد العمليات الناجحة','إجمالي المبيعات (جنيه)','آخر تاريخ حركة'])
 count=0;total=0
 for row in rows:
  ws.append([row['region'],row['mill_name'],row['terminal_id'],row['operations'],row['sales_cents']/100,row['last_day'] or ''])
  ws.cell(ws.max_row,5).number_format='#,##0.00';count+=row['operations'];total+=row['sales_cents']
 ws.append(['الإجمالي','','',count,total/100,'']);ws.cell(ws.max_row,5).number_format='#,##0.00'
 ws.freeze_panes='A6';ws.auto_filter.ref=f'A5:F{ws.max_row-1}'
 for col,width in {'A':20,'B':38,'C':17,'D':24,'E':28,'F':20}.items():ws.column_dimensions[col].width=width
 from openpyxl.styles import Font,PatternFill,Alignment
 for cell in ws[5]:cell.font=Font(bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='123C77');cell.alignment=Alignment(horizontal='center')
 for cell in ws[ws.max_row]:cell.font=Font(bold=True)
 try:ws.add_image(ExcelImage(str(BASE/'static'/'smart-logo.png')),'H1')
 except Exception:pass
 output=BytesIO();wb.save(output);output.seek(0)
 return send_file(output,as_attachment=True,download_name='mills_monthly_'+selected_month()+'.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/transactions')
def transactions():
 p=params();page=max(1,int(request.args.get('page','1')));size=50
 where,args=conditions(p);rf,ra=region_filter();where=append_where(where,rf);args+=ra
 with conn() as c:
  n=c.execute('SELECT COUNT(*) FROM mill_transactions t JOIN mills_profile m ON t.terminal_id=m.terminal_id'+where,args).fetchone()[0]
  rows=[dict(r) for r in c.execute('SELECT t.*,m.mill_name,m.region FROM mill_transactions t JOIN mills_profile m ON t.terminal_id=m.terminal_id'+where+' ORDER BY t.transaction_date DESC,t.id DESC LIMIT ? OFFSET ?',args+[size,(page-1)*size])]
 return render_template('transactions.html',rows=rows,p=p,page=page,pages=(n+size-1)//size,count=n)
@app.route('/alerts')
def alerts():
 region=current_region();rf,ra=region_filter()
 with conn() as c:
  window=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
  q='SELECT d.*,m.mill_name FROM ('+duplicate_sql(window,region)+') d LEFT JOIN mills_profile m ON m.terminal_id=d.terminal_id ORDER BY d.first_at DESC LIMIT 300'
  rows=[dict(r) for r in c.execute(q,ra)]
 return render_template('alerts.html',rows=rows,window=window)


def duplicate_bucket(window):
 return {'day':'t.transaction_day','exact':'t.transaction_date','5min':"substr(t.transaction_date,1,14) || printf('%02d', (CAST(substr(t.transaction_date,15,2) AS INTEGER)/5)*5)"}.get(window,'t.transaction_day')

@app.route('/duplicates')
def duplicates():
 """A separate, paginated view with every actual transaction for the selected duplicate groups."""
 region=current_region()
 window=request.args.get('window','')
 with conn() as c:
  if window not in ('day','5min','exact'):
   window=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
  page=max(1,min(int(request.args.get('page','1')),100000)) if request.args.get('page','1').isdigit() else 1
  sort=request.args.get('sort','recent')
  sort_sql={'recent':'d.last_at DESC','oldest':'d.first_at ASC','copies':'d.copies DESC,d.last_at DESC','amount':'d.amount_cents DESC,d.last_at DESC'}.get(sort,'d.last_at DESC')
  terminal=request.args.get('terminal','').strip()
  pan=request.args.get('pan','').strip()
  date_from=max(month_range()[0],request.args.get('date_from') or month_range()[0])
  date_to=min(month_range()[1],request.args.get('date_to') or month_range()[1])
  where=[];args=[]
  if terminal:where.append('d.terminal_id LIKE ?');args.append('%'+terminal+'%')
  if pan:where.append('d.masked_pan LIKE ?');args.append('%'+pan+'%')
  if date_from:where.append('substr(d.window_key,1,10)>=?');args.append(date_from)
  if date_to:where.append('substr(d.window_key,1,10)<=?');args.append(date_to)
  base='SELECT d.*,m.mill_name,m.region FROM ('+duplicate_sql(window,region)+') d JOIN mills_profile m ON m.terminal_id=d.terminal_id'
  if where:base+=' WHERE '+' AND '.join(where)
  base_args=region_filter()[1]+args
  groups=[dict(r) for r in c.execute(base+' ORDER BY '+sort_sql+' LIMIT 20 OFFSET ?',base_args+[(page-1)*20])]
  bucket=duplicate_bucket(window)
  for g in groups:
   tx=c.execute('SELECT t.id,t.transaction_date,t.transaction_status,t.refnum,t.msgtype,t.upload_batch_id,t.source_row FROM mill_transactions t WHERE t.terminal_id=? AND t.masked_pan=? AND t.amount_cents=? AND '+bucket+'=? AND t.transaction_day BETWEEN ? AND ? ORDER BY t.transaction_date,t.id',(g['terminal_id'],g['masked_pan'],g['amount_cents'],g['window_key'],month_range()[0],month_range()[1])).fetchall()
   g['transactions']=[dict(r) for r in tx]
 return render_template('duplicates.html',groups=groups,page=page,has_next=len(groups)==20,window=window,sort=sort,terminal=terminal,pan=pan,date_from=date_from,date_to=date_to)

@app.route('/export/duplicates.xlsx')
def export_duplicate_details():
 """Export individual matched movements; cap file size to keep the app responsive."""
 region=current_region()
 with conn() as c:
  window=request.args.get('window','')
  if window not in ('day','5min','exact'):
   window=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
  terminal=request.args.get('terminal','').strip();pan=request.args.get('pan','').strip()
  date_from=max(month_range()[0],request.args.get('date_from') or month_range()[0]);date_to=min(month_range()[1],request.args.get('date_to') or month_range()[1])
  filters=[];qargs=region_filter()[1]
  for val,expr in ((terminal,'d.terminal_id LIKE ?'),(pan,'d.masked_pan LIKE ?')):
   if val:filters.append(expr);qargs.append('%'+val+'%')
  if date_from:filters.append('substr(d.window_key,1,10)>=?');qargs.append(date_from)
  if date_to:filters.append('substr(d.window_key,1,10)<=?');qargs.append(date_to)
  groupq='SELECT d.*,m.mill_name,m.region FROM ('+duplicate_sql(window,region)+') d JOIN mills_profile m ON d.terminal_id=m.terminal_id'
  if filters:groupq+=' WHERE '+' AND '.join(filters)
  groupq+=' ORDER BY d.last_at DESC LIMIT 3000'
  wb=Workbook(write_only=True);cover=wb.create_sheet('معلومات التقرير');cover.append(['Smart Digital Services - تقرير العمليات المكررة']);cover.append(['المحافظة',current_region()]);cover.append(['الشهر',selected_month()]);cover.append(['بداية الفترة',month_range()[0]]);cover.append(['نهاية الفترة',month_range()[1]]);cover.add_image(ExcelImage(str(BASE/'static'/'smart-logo.png')),'A7');ws=wb.create_sheet('الحركات المكررة')
  ws.append(['المحافظة','المطحن','رقم الجهاز','البطاقة المقنعة','فترة التكرار','المبلغ جنيه','عدد المجموعة','رقم الحركة','تاريخ الحركة','الحالة','المرجع','نوع العملية','دفعة الاستيراد','صف المصدر'])
  bucket=duplicate_bucket(window)
  for g in c.execute(groupq,qargs):
   for t in c.execute('SELECT id,transaction_date,transaction_status,refnum,msgtype,upload_batch_id,source_row FROM mill_transactions t WHERE t.terminal_id=? AND t.masked_pan=? AND t.amount_cents=? AND '+bucket+'=? AND t.transaction_day BETWEEN ? AND ? ORDER BY t.transaction_date,t.id',(g['terminal_id'],g['masked_pan'],g['amount_cents'],g['window_key'],month_range()[0],month_range()[1])):
    ws.append([g['region'],g['mill_name'],g['terminal_id'],g['masked_pan'],g['window_key'],g['amount_cents']/100,g['copies'],*list(t)])
  out=BytesIO();wb.save(out);out.seek(0)
 return send_file(out,as_attachment=True,download_name='duplicate_transactions.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/mills/new', methods=['POST'])
def add_mill_manual():
 """Register a mill without replacing existing records or importing transactions."""
 if not can('mills_add'):
  return deny()
 if not hmac.compare_digest(str(request.form.get('csrf_token','')), str(session.get('mills_add_csrf',''))):
  return ('طلب غير صالح. افتح صفحة المطاحن مجددًا وأعد المحاولة.', 400)
 terminal=clean(request.form.get('terminal_id')).upper()
 name=clean(request.form.get('mill_name'))
 region=clean(request.form.get('region'))
 status=clean(request.form.get('status')) or 'نشط'
 if not terminal or len(terminal)>50 or not re.fullmatch(r'[A-Z0-9_-]+',terminal):
  flash('رقم الجهاز مطلوب، ويسمح بالأحرف الإنجليزية والأرقام والشرطة فقط (حتى 50 حرفًا).','error')
  return redirect(url_for('mills'))
 if not name or len(name)>200:
  flash('يرجى إدخال اسم المطحن (حتى 200 حرف).','error')
  return redirect(url_for('mills'))
 if not region or len(region)>100:
  flash('يرجى إدخال المحافظة (حتى 100 حرف).','error')
  return redirect(url_for('mills'))
 if status not in ('نشط','متوقف'):
  flash('حالة المطحن غير صالحة.','error')
  return redirect(url_for('mills'))
 try:
  with conn() as c:
   c.execute('INSERT INTO mills_profile(terminal_id,mill_name,region,status) VALUES(?,?,?,?)',
             (terminal,name,region,status))
 except sqlite3.IntegrityError:
  flash('رقم الجهاز مسجل بالفعل؛ لم يتم تعديل بيانات المطحن الموجود.','error')
 else:
  session['selected_region']=region
  flash('تمت إضافة المطحن بنجاح.','ok')
 return redirect(url_for('mills'))

@app.route('/mills')
def mills():
 if 'mills_add_csrf' not in session:
  session['mills_add_csrf']=secrets.token_urlsafe(24)
 rf,ra=region_filter()
 with conn() as c:
  rows=[dict(r) for r in c.execute('SELECT m.*,COUNT(t.id) n,COALESCE(SUM(t.amount_cents),0) amount FROM mills_profile m LEFT JOIN mill_transactions t ON t.terminal_id=m.terminal_id'+(' WHERE '+rf if rf else '')+' GROUP BY m.terminal_id ORDER BY m.region,m.mill_name',ra)]
 return render_template('mills.html',rows=rows)
# One background import at a time. Progress is committed to SQLite between chunks.
IMPORT_LOCK=threading.Lock()
QUEUE_LOCK=threading.Lock()
IMPORT_THREADS={}

def _run_import_job(job_id, file_path, filename, kind, sheet):
 try:
  with IMPORT_LOCK:
   db_write_with_retry(lambda c:c.execute("UPDATE import_jobs SET status='running' WHERE id=?",(job_id,)))
   if kind=='mills':
    result=import_mills(file_path,sheet)
    with conn() as c:
     c.execute('UPDATE import_jobs SET processed=?,inserted=?,skipped=? WHERE id=?',(result['inserted_or_updated']+result['skipped'],result['inserted_or_updated'],result['skipped'],job_id))
   else:
    _stream_import_transactions(job_id,file_path,sheet,filename)
   db_write_with_retry(lambda c:c.execute("UPDATE import_jobs SET status='completed',finished_at=CURRENT_TIMESTAMP WHERE id=?",(job_id,)))
 except Exception as exc:
  app.logger.exception('Import job %s failed',job_id)
  try:
   db_write_with_retry(lambda c:c.execute("UPDATE import_jobs SET status='failed',error_message=?,finished_at=CURRENT_TIMESTAMP WHERE id=?",(str(exc)[:1000],job_id)))
  except sqlite3.Error:app.logger.exception('Could not record failure status')
 finally:
  Path(file_path).unlink(missing_ok=True)
  IMPORT_THREADS.pop(job_id,None)

def _stream_import_transactions(bid,path,sheet,filename):
 wb=load_workbook(path,read_only=True,data_only=True)
 try:
  if sheet not in wb.sheetnames:raise ValueError('الشيت غير موجود: '+sheet)
  ws=wb[sheet]
  total=max(0,(ws.max_row or 1)-1)
  iterator=ws.iter_rows(values_only=True)
  try: cols=column_mapping(next(iterator))
  except StopIteration:raise ValueError('شيت فارغ')
  validate_core_columns(cols)
  def val(row,col):return mapped_value(row,cols,col)
  with conn() as c:
   known={r[0] for r in c.execute('SELECT terminal_id FROM mills_profile')}
  def start_batch(c):
   c.execute("UPDATE import_jobs SET total=? WHERE id=?",(total,bid))
   c.execute("INSERT OR IGNORE INTO upload_batches(id,file_name,kind) VALUES(?,?,?)",(bid,filename,'transactions'))
  db_write_with_retry(start_batch)
  inserted=skipped=unknown=issue_count=processed=0
  tx=[];issues=[];audit=[]
  insert_sql='''INSERT OR IGNORE INTO mill_transactions(transaction_key,terminal_id,masked_pan,transaction_date,transaction_day,amount_cents,transaction_status,upload_batch_id,refnum,msgtype,entity_id,local_time,cardproduct,issuer,pcode,address1,source_row) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'''
  issue_sql='''INSERT INTO import_issues(batch_id,source_row,issue_type,field_name,field_value,terminal_id,reason,original_row) VALUES(?,?,?,?,?,?,?,?)'''
  def add_issue(nr,row,typ,col,value,term,reason):
   nonlocal issue_count
   issue_count+=1
   issues.append((bid,nr,typ,col,clean(value)[:200],term,reason,json.dumps([str(v) if v is not None else '' for v in row],ensure_ascii=False,default=str)[:20000]))
  def flush():
   nonlocal inserted,skipped
   # Each batch is a separate short transaction to keep other pages responsive.
   # Retry the complete transaction; update Python counters only after commit.
   def save_chunk(c):
    n=0
    if tx:
     before=c.total_changes
     c.executemany(insert_sql,tx)
     n=c.total_changes-before
    if issues:c.executemany(issue_sql,issues)
    if audit:c.executemany('INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)',audit)
    c.execute('UPDATE upload_batches SET inserted=?,skipped=?,unknown=? WHERE id=?',(inserted+n,skipped+len(tx)-n,unknown,bid))
    c.execute('UPDATE import_jobs SET processed=?,inserted=?,skipped=?,unknown=?,issue_count=? WHERE id=?',(processed,inserted+n,skipped+len(tx)-n,unknown,issue_count,bid))
    return n
   n=db_write_with_retry(save_chunk)
   inserted+=n;skipped+=len(tx)-n
   tx.clear();issues.clear();audit.clear()
  for nr,row in enumerate(iterator,start=2):
   processed+=1
   if not any(v is not None for v in row):
    if processed%500==0:flush()
    continue
   term=clean(val(row,'TERMID'))
   if term not in known:
    unknown+=1
    audit.append((bid,nr,term,'Terminal غير موجود في بيانات المطاحن'))
    add_issue(nr,row,'جهاز غير معروف','TERMID',term,term,'رقم الجهاز غير مسجل في بيانات المطاحن')
   else:
    try:
     pan=clean(val(row,'MASK_PAN'));day=dt(val(row,'TRANDATE'));cents=money(val(row,'8'))
     if not pan:raise ValueError('رقم البطاقة فارغ')
     tim=time_str(val(row,'LOCAL_TIME'));ref=clean(val(row,'REFNUM'))
     key='|'.join([term,pan,day,tim,str(cents),ref,clean(val(row,'MSGTYPE')),clean(val(row,'PCODE'))])
     code=clean(val(row,'RESPCODE'))
     status='Success' if code in ('0','00') else ('Declined' if code else 'Unknown')
     tx.append((key,term,pan,day+' '+tim,day,cents,status,bid,ref,clean(val(row,'MSGTYPE')),clean(val(row,'ENTITYID')),tim,clean(val(row,'CARDPRODUCT')),clean(val(row,'ISSUER')),clean(val(row,'PCODE')),clean(val(row,'ADDRESS1')),nr))
    except (ValueError,TypeError) as exc:
     skipped+=1
     reason=str(exc);col='MASK_PAN' if 'البطاقة' in reason else ('TRANDATE' if 'تاريخ' in reason else ('8' if 'مبلغ' in reason else 'غير محدد'))
     add_issue(nr,row,'بيانات غير صالحة',col,val(row,col),term,reason)
   if processed%500==0:flush()
  flush()
 finally:wb.close()

@app.route('/reconcile', methods=['POST'])
def reconcile():
 """Compare each source row to the actual SQLite record without importing it."""
 if not can('mills_add'):return deny()
 f=request.files.get('file')
 if not f or not f.filename or not f.filename.lower().endswith('.xlsx'):
  flash('اختر ملف Excel للمطابقة','error');return redirect(url_for('uploads'))
 from tempfile import NamedTemporaryFile
 temp=None
 try:
  with NamedTemporaryFile(suffix='.xlsx',delete=False,dir=str(BASE/'data')) as tf:
   temp=Path(tf.name); f.save(tf)
  wb=load_workbook(str(temp),read_only=True,data_only=True)
  sheet=request.form.get('sheet') or 'MillTRans'
  if sheet not in wb.sheetnames:
   if len(wb.sheetnames)==1: sheet=wb.sheetnames[0]
   else:raise ValueError('الشيت غير موجود: '+sheet)
  ws=wb[sheet];it=ws.iter_rows(values_only=True)
  cols=column_mapping(next(it));validate_core_columns(cols)
  region=current_region();start,end=month_range()
  # Snapshot available keys and statuses for the selected date range.
  with conn() as c:
   region_sql=' AND m.region=?' if region!='الكل' else ''
   bind=[start,end]+([region] if region!='الكل' else [])
   db_records={r['transaction_key']:(r['transaction_status'],r['amount_cents']) for r in c.execute("""
     SELECT t.transaction_key,t.transaction_status,t.amount_cents
     FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id
     WHERE t.transaction_day BETWEEN ? AND ?"""+region_sql,bind)}
   profiles={r['terminal_id']:r['region'] for r in c.execute('SELECT terminal_id,region FROM mills_profile')}
  counts={'source':0,'amount':0,'in_db':0,'found_amount':0,'missing':0,'missing_amount':0,'failed':0}
  problems=[]; seen_keys=set()
  for nr,row in enumerate(it,start=2):
   if not any(x is not None and str(x).strip() for x in row):continue
   val=lambda name:mapped_value(row,cols,name)
   term=clean(val('TERMID'))
   if region!='الكل' and profiles.get(term)!=region:continue
   try:
    day=dt(val('TRANDATE'))
    if not start<=day<=end:continue
    pan=clean(val('MASK_PAN'));cents=money(val('8'))
    if not pan:raise ValueError('رقم البطاقة فارغ')
    code=clean(val('RESPCODE'))
    # Compare only successful financial transactions.
    if code not in ('0','00'):continue
    key='|'.join([term,pan,day,time_str(val('LOCAL_TIME')),str(cents),clean(val('REFNUM')),clean(val('MSGTYPE')),clean(val('PCODE'))])
    counts['source']+=1;counts['amount']+=cents
    if key in seen_keys:
     problems.append([nr,term,day,clean(val('REFNUM')),pan,cents/100,'مكرر داخل الملف المصدر'])
     continue
    seen_keys.add(key)
    existing=db_records.get(key)
    if existing and existing[0]=='Success':
     counts['in_db']+=1;counts['found_amount']+=cents
    else:
     counts['missing']+=1;counts['missing_amount']+=cents
     reason='موجود بحالة '+existing[0] if existing else ('رقم الجهاز غير مسجل' if term not in profiles else 'غير موجود في قاعدة البيانات')
     problems.append([nr,term,day,clean(val('REFNUM')),pan,cents/100,reason])
   except (ValueError,TypeError,OverflowError) as exc:
    counts['failed']+=1
    problems.append([nr,term,'',clean(val('REFNUM')),clean(val('MASK_PAN')),clean(val('8')),str(exc)])
  wb.close()
  report=Workbook();sh=report.active;sh.title='مطابقة الحركات'
  sh.append(['تقرير مطابقة الحركات - ملف Excel مقابل قاعدة بيانات البرنامج'])
  sh.append(['المحافظة',region,'من',start,'إلى',end])
  sh.append(['عدد الحركات الناجحة في المصدر',counts['source'],'مجموع المصدر (جنيه)',counts['amount']/100])
  sh.append(['الموجودة بنجاح في القاعدة',counts['in_db'],'مجموع الموجودة (جنيه)',counts['found_amount']/100])
  sh.append(['الناقصة / غير الناجحة',counts['missing'],'مجموعها (جنيه)',counts['missing_amount']/100])
  sh.append(['صفوف غير صالحة',counts['failed']]);sh.append([])
  sh.append(['رقم الصف','الجهاز','التاريخ','رقم المرجع','البطاقة المقنعة','المبلغ بالجنيه','السبب'])
  for p in problems:sh.append(p)
  sh.freeze_panes='A9'
  from openpyxl.styles import Font, PatternFill,Alignment
  for cell in sh[8]:cell.font=Font(color='FFFFFF',bold=True);cell.fill=PatternFill('solid',fgColor='185A8C')
  for col,wid in {'A':17,'B':20,'C':17,'D':25,'E':28,'F':21,'G':44}.items():sh.column_dimensions[col].width=wid
  sh.auto_filter.ref=f'A8:G{max(8,sh.max_row)}'
  output=BytesIO();report.save(output);output.seek(0)
  return send_file(output,as_attachment=True,download_name='mills_reconciliation.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
 except Exception as exc:
  app.logger.exception('Reconciliation failed')
  flash('تعذر إجراء المطابقة: '+str(exc)[:180],'error');return redirect(url_for('uploads'))
 finally:
  if temp:temp.unlink(missing_ok=True)

@app.route('/uploads',methods=['GET','POST'])
def uploads():
 if request.method=='POST':
  if not can('mills_add'):return deny()
  f=request.files.get('file');kind=request.form.get('kind','transactions')
  if kind not in ('mills','transactions') or not f or not f.filename or not f.filename.lower().endswith('.xlsx'):
   flash('يجب تحديد نوع الملف ورفع ملف XLSX','error');return redirect(url_for('uploads'))
  # Synchronize job registration without blocking the long-running worker.
  with QUEUE_LOCK:
   try:
    with conn() as c:
     active=c.execute("SELECT 1 FROM import_jobs WHERE status IN ('running','queued') LIMIT 1").fetchone()
    if active:
     flash('يوجد استيراد جارٍ. يمكنك تصفح الصفحات حتى اكتماله.','error')
     return redirect(url_for('uploads'))
    bid=str(uuid.uuid4());filename=secure_filename(f.filename) or 'upload.xlsx'
    dest=BASE/'data'/('incoming_'+bid+'.xlsx')
    f.save(dest)
    sheet=request.form.get('sheet') or ('MillsData' if kind=='mills' else 'MillTRans')
    db_write_with_retry(lambda c:c.execute('INSERT INTO import_jobs(id,filename,kind,sheet,status) VALUES(?,?,?,?,?)',(bid,f.filename[:240],kind,sheet,'queued')))
   except sqlite3.OperationalError as exc:
    if 'dest' in locals():dest.unlink(missing_ok=True)
    app.logger.exception('Could not register import job')
    flash('قاعدة البيانات مشغولة حاليًا. أغلق أي نسخة أخرى من البرنامج وأعد المحاولة بعد قليل.','error')
    return redirect(url_for('uploads'))
  thread=threading.Thread(target=_run_import_job,args=(bid,str(dest),f.filename,kind,sheet),daemon=True)
  IMPORT_THREADS[bid]=thread;thread.start()
  flash('تم قبول الملف وبدأ الاستيراد في الخلفية. يمكنك استخدام بقية الصفحات.','ok')
  return redirect(url_for('uploads'))
 with conn() as c:
  jobs=[dict(r) for r in c.execute('SELECT * FROM import_jobs ORDER BY started_at DESC LIMIT 30')]
  batches=[dict(r) for r in c.execute('SELECT * FROM upload_batches ORDER BY created_at DESC LIMIT 30')]
  audit=[dict(r) for r in c.execute('SELECT * FROM audit_log ORDER BY id DESC LIMIT 30')]
  for b in batches:b['issue_count']=c.execute('SELECT COUNT(*) FROM import_issues WHERE batch_id=?',(b['id'],)).fetchone()[0]
 return render_template('uploads.html',jobs=jobs,batches=batches,audit=audit)

@app.route('/api/import-jobs')
def import_jobs_api():
 with conn() as c:
  jobs=[dict(r) for r in c.execute('SELECT * FROM import_jobs ORDER BY started_at DESC LIMIT 30')]
 return jsonify(jobs)

@app.route('/uploads/history/<batch_id>/delete', methods=['POST'])
def delete_upload_history(batch_id):
 """Delete import-history records, NEVER the imported mill transactions.

 The SMART DispatcherMiddleware verifies the manager session and supplies
 trusted smart.account in WSGI environ. Do not accept roles from request headers.
 """
 if not can('mills_delete'):
  return ('Access denied: no delete permission', 403)
 if not re.fullmatch(r'[a-fA-F0-9-]{36}', batch_id):
  return ('رقم سجل غير صالح', 400)
 with conn() as c:
  job=c.execute('SELECT status FROM import_jobs WHERE id=?',(batch_id,)).fetchone()
  batch=c.execute('SELECT id FROM upload_batches WHERE id=?',(batch_id,)).fetchone()
  if not job and not batch:
   flash('سجل الاستيراد غير موجود','error')
   return redirect(url_for('uploads'))
  if job and job['status'] in ('running','queued'):
   flash('لا يمكن حذف سجل الاستيراد أثناء تنفيذ المهمة','error')
   return redirect(url_for('uploads'))
  # Remove history/diagnostic records only, never mill_transactions.
  c.execute('DELETE FROM import_issues WHERE batch_id=?',(batch_id,))
  c.execute('DELETE FROM audit_log WHERE batch_id=?',(batch_id,))
  c.execute('DELETE FROM import_jobs WHERE id=?',(batch_id,))
  c.execute('DELETE FROM upload_batches WHERE id=?',(batch_id,))
 flash('تم حذف سجل الاستيراد دون حذف حركات المطاحن','ok')
 return redirect(url_for('uploads'))

CODE_FIELDS=(('terminal_id','رقم الجهاز / كود المطحن'),('refnum','رقم المرجع (RRN)'),('transaction_key','مفتاح العملية'),('masked_pan','رقم البطاقة المقنّع'))

def cleanup_filter(form):
 field=form.get('field','terminal_id');mode=form.get('mode','exact');code=clean(form.get('code'))
 if field not in dict(CODE_FIELDS):return None,'حقل غير صالح.'
 if mode not in ('exact','prefix'):return None,'طريقة المطابقة غير صالحة.'
 if not code or len(code)>60:return None,'اكتب الكود (حتى 60 حرفًا).'
 if field=='terminal_id':code=code.upper()
 if mode=='prefix' and len(code)<2:return None,'البادئة قصيرة؛ اكتب حرفين على الأقل لتجنب حذف واسع.'
 d1=(form.get('date_from') or '').strip();d2=(form.get('date_to') or '').strip()
 for d in (d1,d2):
  if d and not re.fullmatch(r'\d{4}-\d{2}-\d{2}',d):return None,'تاريخ غير صالح.'
 col='t.'+field
 if mode=='exact':w=[col+'=?'];a=[code]
 else:w=[col+'>=?',col+'<?'];a=[code,code[:-1]+chr(ord(code[-1])+1)]
 if d1:w.append('t.transaction_day>=?');a.append(d1)
 if d2:w.append('t.transaction_day<=?');a.append(d2)
 return {'field':field,'mode':mode,'code':code,'date_from':d1,'date_to':d2,'where':' AND '.join(w),'args':a},''

@app.route('/cleanup',methods=['GET','POST'])
def cleanup():
 """Delete imported mill transactions by exact code or code prefix (needs mills_delete). Preview first, typed confirmation."""
 if not can('mills_delete'):return deny()
 if 'mills_cleanup_csrf' not in session:session['mills_cleanup_csrf']=secrets.token_urlsafe(24)
 ctx={'fields':CODE_FIELDS,'f':{'field':'terminal_id','mode':'exact','code':'','date_from':'','date_to':''},'result':None,'csrf':session['mills_cleanup_csrf']}
 if request.method=='POST':
  if not hmac.compare_digest(str(request.form.get('csrf_token','')),str(session['mills_cleanup_csrf'])):
   return ('طلب غير صالح. أعد فتح الصفحة وحاول مجددًا.',400)
  flt,err=cleanup_filter(request.form)
  if err:flash(err,'error')
  else:
   ctx['f']=flt
   with conn() as c:
    row=dict(c.execute('SELECT COUNT(*) n,COALESCE(SUM(t.amount_cents),0) cents,COUNT(DISTINCT t.terminal_id) terminals,MIN(t.transaction_day) d1,MAX(t.transaction_day) d2 FROM mill_transactions t WHERE '+flt['where'],flt['args']).fetchone())
    if request.form.get('action')=='delete':
     if request.form.get('confirm_text','').strip()!='حذف' or str(row['n'])!=request.form.get('expect_n','') or row['n']==0:
      flash('لم يُحذف شيء: التأكيد غير صحيح أو تغيّر عدد العمليات منذ المعاينة. أعد المعاينة.','error')
     else:
      c.execute('DELETE FROM mill_transactions WHERE id IN (SELECT t.id FROM mill_transactions t WHERE '+flt['where']+')',flt['args'])
      c.execute('INSERT INTO audit_log(batch_id,source_row,terminal_id,reason) VALUES(?,?,?,?)',('manual-delete',None,flt['code'] if flt['field']=='terminal_id' else '',f"حذف {row['n']} عملية — {flt['field']} {'يبدأ بـ' if flt['mode']=='prefix' else '='} {flt['code']} {flt['date_from']}..{flt['date_to']} — بواسطة {request.environ.get('smart.account','')}"))
      flash(f"تم حذف {row['n']:,} عملية. سجل الحذف محفوظ في audit_log.",'ok')
      return redirect(url_for('cleanup'))
    else:
     row['sample']=[dict(r) for r in c.execute('SELECT t.terminal_id,t.transaction_day,t.amount_cents,t.transaction_status,t.refnum FROM mill_transactions t WHERE '+flt['where']+' ORDER BY t.transaction_day DESC,t.id DESC LIMIT 10',flt['args'])]
     row['by_terminal']=[dict(r) for r in c.execute('SELECT t.terminal_id,COUNT(*) n,SUM(t.amount_cents) cents FROM mill_transactions t WHERE '+flt['where']+' GROUP BY t.terminal_id ORDER BY n DESC LIMIT 10',flt['args'])]
     ctx['result']=row
 return render_template('cleanup.html',**ctx)

@app.route('/uploads/issues/<batch_id>.xlsx')
def download_import_issues(batch_id):
 with conn() as c:
  batch=c.execute('SELECT id,file_name,created_at FROM upload_batches WHERE id=?',(batch_id,)).fetchone()
  if not batch:return ('عملية الاستيراد غير موجودة',404)
  rows=c.execute('SELECT source_row,issue_type,field_name,field_value,terminal_id,reason,original_row FROM import_issues WHERE batch_id=? ORDER BY source_row,id',(batch_id,))
  wb=Workbook(write_only=True)
  ws=wb.create_sheet('أخطاء الاستيراد')
  ws.append(['رقم الصف في Excel','نوع المشكلة','العمود','القيمة','رقم الجهاز','سبب الخطأ','بيانات الصف الأصلية'])
  for r in rows:ws.append(list(r))
  output=BytesIO();wb.save(output);output.seek(0)
 return send_file(output,as_attachment=True,download_name='import_errors_'+batch_id[:8]+'.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/settings',methods=['POST'])
def settings():
 if not can('mills_settings'):return deny()
 window=request.form.get('window','day')
 if window not in ('day','exact','5min'):return jsonify({'error':'invalid window'}),400
 with conn() as c:c.execute("UPDATE mills_settings SET value=? WHERE key='duplicate_window'",(window,))
 flash('تم تحديث إعداد التنبيهات','ok');return redirect(url_for('alerts'))
@app.route('/export/transactions.csv')
def export_transactions():
 import csv,io
 p=params();where,args=conditions(p);rf,ra=region_filter();where=append_where(where,rf);args+=ra
 def generate():
  sio=io.StringIO();w=csv.writer(sio)
  w.writerow(['id','terminal_id','mill_name','region','masked_pan','transaction_date','amount_egp','transaction_status','refnum','upload_batch_id']);yield '\ufeff'+sio.getvalue();sio.seek(0);sio.truncate(0)
  with conn() as c:
   cur=c.execute('SELECT t.id,t.terminal_id,m.mill_name,m.region,t.masked_pan,t.transaction_date,t.amount_cents,t.transaction_status,t.refnum,t.upload_batch_id FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id'+where+' ORDER BY t.transaction_date DESC',args)
   for r in cur:
    x=list(r);x[6]=f'{x[6]/100:.2f}';w.writerow(x);yield sio.getvalue();sio.seek(0);sio.truncate(0)
 return Response(stream_with_context(generate()),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=transactions.csv'})
@app.route('/export/alerts.csv')
def export_alerts():
 import csv,io
 # Resolve the region/filters up front, inside the request context: current_region()/region_filter()
 # read session/request state, which is gone once the generator body below actually runs (it is only
 # pulled by the WSGI server after this view returns, so touching request-bound state lazily would crash
 # with "Working outside of request context" - this previously made /export/alerts.csv fail for everyone).
 region=current_region();window_args=region_filter()[1]
 def generate():
  sio=io.StringIO();w=csv.writer(sio);w.writerow(['terminal_id','masked_pan','window_key','amount_egp','copies','first_at','last_at']);yield '\ufeff'+sio.getvalue();sio.seek(0);sio.truncate(0)
  with conn() as c:
   window=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
   for r in c.execute(duplicate_sql(window,region),window_args):
    x=list(r);x[3]=f'{x[3]/100:.2f}';w.writerow(x);yield sio.getvalue();sio.seek(0);sio.truncate(0)
 return Response(stream_with_context(generate()),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=duplicate_alerts.csv'})
@app.route('/api/openapi.json')
def openapi():
 paths={p:{'get':{'summary':s,'responses':{'200':{'description':'Success'}}}} for p,s in [('/','Dashboard'),('/transactions','Search transactions'),('/alerts','Duplicate alerts'),('/duplicates','Detailed duplicate transactions'),('/export/duplicates.xlsx','Export duplicate transactions'),('/mills','Mill profiles'),('/uploads','Upload history and audit'),('/api/import-jobs','Background import progress'),('/export/transactions.csv','Export transactions'),('/export/alerts.csv','Export alerts')]}
 paths['/uploads']['post']={'summary':'Upload XLSX; multipart fields file, kind=mills|transactions, sheet','responses':{'302':{'description':'Redirect'}}}
 paths['/settings']={'post':{'summary':'Update duplicate window: day, exact, 5min','responses':{'302':{'description':'Redirect'}}}}
 return jsonify({'openapi':'3.0.3','info':{'title':'Mills Analytics API','version':'1.0.0'},'paths':paths})
@app.route('/api/stats')
def api_stats():
 with conn() as c:
  rf,ra=region_filter();r=c.execute('SELECT COUNT(*) transactions,COALESCE(SUM(t.amount_cents),0)/100.0 amount_egp,COUNT(DISTINCT t.terminal_id) active_mills FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id'+(' WHERE '+rf+' AND ' if rf else ' WHERE ')+'t.transaction_day BETWEEN ? AND ?',ra+list(month_range())).fetchone()
 return jsonify(dict(r))
@app.route('/api/transactions')
def api_transactions():
 p=params();where,args=conditions(p);rf,ra=region_filter();where=append_where(where,rf);args+=ra
 with conn() as c:rows=[dict(r) for r in c.execute('SELECT t.id,t.terminal_id,t.masked_pan,t.transaction_date,t.amount_cents,t.transaction_status,t.refnum,m.mill_name FROM mill_transactions t JOIN mills_profile m ON m.terminal_id=t.terminal_id'+where+' ORDER BY t.id DESC LIMIT 1000',args)]
 return jsonify(rows)
@app.route('/api/alerts')
def api_alerts():
 with conn() as c:
  window=c.execute("SELECT value FROM mills_settings WHERE key='duplicate_window'").fetchone()[0]
  rows=[dict(r) for r in c.execute(duplicate_sql(window,current_region())+' LIMIT 1000',region_filter()[1])]
 return jsonify(rows)
@app.template_filter('egp')
def egp(cents):return f'{(cents or 0)/100:,.2f}'
@app.template_filter('number')
def number(v):return f'{v or 0:,}'
def create_mills_app(template_dir: str | None = None, static_dir: str | None = None):
 """Factory wrapper for mounting the Mills sub-app inside unified_server."""
 from jinja2 import FileSystemLoader
 tpl = str(Path(template_dir) if template_dir else (BASE / 'templates'))
 stc = str(Path(static_dir) if static_dir else (BASE / 'static'))
 app.template_folder = tpl
 app.jinja_loader = FileSystemLoader(tpl)
 app.static_folder = stc
 return app

if __name__=='__main__':
 import argparse
 parser=argparse.ArgumentParser();parser.add_argument('--init-import',type=str,help='Excel path for first import');parser.add_argument('--no-run',action='store_true');parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--port',type=int,default=5000)
 args=parser.parse_args();init_db()
 if args.init_import:
  print('Importing mills...',flush=True);print(import_mills(args.init_import),flush=True)
  print('Importing transactions...',flush=True);print(import_transactions(args.init_import),flush=True)
 if not args.no_run:app.run(host=args.host,port=args.port,debug=False)
else:init_db()
