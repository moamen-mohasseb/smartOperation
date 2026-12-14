"""SMART unified: distinct DBs and route namespaces; login shared by modules."""
import os,sqlite3,secrets,json,ipaddress,io,time,hmac,hashlib,re
from sections import PERM_GROUPS,PERM_KEYS,perm_section,nav_payload,visible_sections,authorize,readonly_section,STAFF_GROUP,STAFF_KEYS,STAFF_ENDPOINTS,STAFF_EXTRA_GROUPS,STAFF_EXTRA_KEYS
from datetime import timedelta
from contextlib import contextmanager
from pathlib import Path
from flask import request,session,redirect,url_for,flash,abort,render_template_string,send_file,g
from werkzeug.security import generate_password_hash,check_password_hash
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.wrappers import Request, Response
from app import app,DB,BASE,page,main_sections
from allowances import bp as advance_bp,setup as advance_setup
from reserve import bp as reserve_bp,setup as reserve_setup
import sys
ROOT=Path(__file__).resolve().parent
if not (ROOT/'smart.db').is_file():
 raise RuntimeError('smart.db is missing; place verified merged database beside app.py before starting')
os.environ['MILLS_DB']=str(ROOT/'smart.db')
CONFIG=ROOT/'network_settings.json'
def load_settings():
 try:
  data=json.loads(CONFIG.read_text(encoding='utf8'))
 except (OSError,ValueError):data={}
 return {'host':data.get('host','0.0.0.0'),'port':data.get('port',5055),'public_ip':data.get('public_ip','127.0.0.1')}

sys.path.insert(0,str(ROOT/'mills_app'))
import importlib.util
spec=importlib.util.spec_from_file_location('mills_module',str(ROOT/'mills_app'/'app.py'))
mills=importlib.util.module_from_spec(spec);spec.loader.exec_module(mills)
mills.app.template_folder=str(ROOT / 'mills_app' / 'templates')
# Explicit loader: template_folder alone can leave a cached Jinja loader pointed at the wrong folder.
from jinja2 import FileSystemLoader
mills.app.jinja_loader = FileSystemLoader(str(ROOT / 'mills_app' / 'templates'))
mills.app.static_folder=str(ROOT / 'mills_app' / 'static')
# SMART_MERCHANTS_V1: merchant onboarding & operations system, same smart.db (tables mch_*), own mount point.
mspec=importlib.util.spec_from_file_location('merchant_module',str(ROOT/'merchant_app'/'app.py'))
merchant=importlib.util.module_from_spec(mspec);mspec.loader.exec_module(merchant)
merchant.app.jinja_loader=FileSystemLoader(str(ROOT/'merchant_app'/'templates'))

secretfile=ROOT/'.smart_secret'
if not secretfile.exists():
 secretfile.write_text(secrets.token_hex(32),encoding='utf8')
 try:os.chmod(secretfile,0o600)
 except OSError:pass
app.secret_key=secretfile.read_text(encoding='utf8').strip()
merchant.app.secret_key=hashlib.sha256((app.secret_key+':merchant-filters').encode()).hexdigest()
app.config.update(SESSION_COOKIE_SAMESITE='Strict',SESSION_COOKIE_HTTPONLY=True,PERMANENT_SESSION_LIFETIME=timedelta(hours=8))
app.register_blueprint(advance_bp);advance_setup(DB,page)
app.register_blueprint(reserve_bp);reserve_setup(DB,page)
from settlements import bp as settlements_bp, setup as settlements_setup
app.register_blueprint(settlements_bp);settlements_setup(DB,page)
import mobile as mobile_app, settlements as settlements_module
app.register_blueprint(mobile_app.bp)
from staff_requests import bp as staff_requests_bp, setup as staff_requests_setup
app.register_blueprint(staff_requests_bp);staff_requests_setup(DB,page)

@contextmanager
def auth_db():
 c=sqlite3.connect(DB,timeout=30);c.row_factory=sqlite3.Row
 try:
  c.execute('CREATE TABLE IF NOT EXISTS app_users(username TEXT PRIMARY KEY,role TEXT NOT NULL,password_hash TEXT NOT NULL)')
  c.execute('CREATE TABLE IF NOT EXISTS user_permissions(username TEXT PRIMARY KEY,perms TEXT NOT NULL DEFAULT \'\')')
  c.commit()
  yield c
  c.commit()
 except BaseException:
  c.rollback();raise
 finally:c.close()

def has_users():
 with auth_db() as c:return c.execute('SELECT COUNT(*) n FROM app_users').fetchone()['n']>=2

# SMART_SECTIONS_V1: every section can be switched on/off per custom account (role 'mills_manager' is kept
# in the database for compatibility and now simply means "account with chosen section permissions").
USERNAME_RE=re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{2,29}$')
def raw_perms(c,username):
 """(permissions, disabled) exactly as stored; accounts created before the sections screen keep mills access."""
 row=c.execute('SELECT perms FROM user_permissions WHERE username=?',(username,)).fetchone()
 stored=[p for p in ((row['perms'] if row else '') or '').split(',') if p]
 perms={p for p in stored if p in PERM_KEYS}
 if 'no_mills' not in stored:perms.add('mills_view')
 return perms,('disabled' in stored)

def raw_staff(c,username):
 """(enabled staff screens, disabled) for the shared staff account; no row means everything on (old behaviour)."""
 row=c.execute('SELECT perms FROM user_permissions WHERE username=?',(username,)).fetchone()
 if not row:return set(STAFF_KEYS),False
 stored=[p for p in (row['perms'] or '').split(',') if p]
 return {p for p in stored if p in STAFF_KEYS or p in STAFF_EXTRA_KEYS},('disabled' in stored)

def staff_home(sp):
 if 'staff_custody' in sp:return url_for('allowances.home')
 if 'staff_requests' in sp:return url_for('staff_requests.my_requests')
 if 'staff_treasury' in sp:return url_for('staff_requests.home')
 if 'staff_mills' in sp:return '/mills-analytics/'
 for s_ in visible_sections(sp):return s_['url']
 return url_for('change_password')

def get_perms(c,username,role):
 if role=='staff':
  sp,disabled=raw_staff(c,username);return set() if disabled else sp
 if role=='manager':return set(PERM_KEYS)
 if role!='mills_manager':return set()
 perms,disabled=raw_perms(c,username)
 return set() if disabled else perms

def pack_perms(form):
 on={k for k in PERM_KEYS if form.get('perm_'+k)}
 if not any(k.endswith('_view') for k in on):return [],'شغّل قسمًا واحدًا على الأقل.'
 for k in on:
  if perm_section(k)+'_view' not in on:return [],'صلاحيات التعديل والإضافة والحذف تتطلب تشغيل القسم نفسه.'
 stored=[k for k in PERM_KEYS if k in on and k!='mills_view']
 if 'mills_view' not in on:stored.append('no_mills')
 return stored,''

def current_perms():
 role=session.get('role')
 if role=='manager':return set(PERM_KEYS)
 if role in ('mills_manager','staff') and session.get('account'):
  with auth_db() as c:return get_perms(c,session['account'],role)
 return set()

mobile_app.setup(mills,settlements_module,DB,current_perms)

@app.context_processor
def nav_context():
 role=session.get('role');perms=set()
 if role=='manager':perms=set(PERM_KEYS)
 elif role=='mills_manager' and session.get('account'):
  with auth_db() as c:perms=get_perms(c,session['account'],'mills_manager')
 ro=readonly_section(request.endpoint,perms) if role=='mills_manager' else None
 staff_perms=set()
 if role=='staff' and session.get('account'):
  with auth_db() as c:staff_perms=get_perms(c,session['account'],'staff')
 staff_extra={k for k in staff_perms if k in STAFF_EXTRA_KEYS}
 if role=='staff' and request.endpoint not in STAFF_ENDPOINTS:
  ro=readonly_section(request.endpoint,staff_extra)
 if role=='staff' and request.endpoint and request.endpoint.startswith('settlements.'):
  ro='settlements'
 return {'staff_sections':visible_sections(staff_extra),'staff_perms':staff_perms,'user_perms':perms,'nav_sections':visible_sections(perms),'ro_notice':'هذا القسم متاح لحسابك للعرض فقط؛ التعديل غير مفعّل لك.' if ro else ''}

@app.before_request
def auth_guard():
 if request.endpoint in ('login','first_setup','logout','logo_file','static','mobile.manifest'):return
 if not has_users():return redirect(url_for('first_setup'))
 if not session.get('role'):return redirect(url_for('login'))
 if session.get('account'):
  with auth_db() as c:
   current=c.execute('SELECT role,password_hash FROM app_users WHERE username=?',(session['account'],)).fetchone()
  if not current or current['role']!=session.get('role') or not hmac.compare_digest(session.get('pw_version',''),hashlib.sha256(current['password_hash'].encode()).hexdigest()):
   session.clear();return redirect(url_for('login'))
 if session.get('role')=='manager':
  g.section_perms=set(PERM_KEYS)
 if session.get('role')=='mills_manager':
  with auth_db() as c:perms,disabled=raw_perms(c,session.get('account'))
  if disabled:session.clear();return redirect(url_for('login'))
  g.section_perms=set(perms)
  ep=request.endpoint
  if ep in ('change_password','mobile.home'):return
  if ep=='main_sections':
   secs=visible_sections(perms)
   return redirect(secs[0]['url']) if len(secs)==1 else None
  if not authorize(ep,request.method,perms):abort(403)
  return
 if session.get('role')=='staff':
  g.section_perms=set()
  with auth_db() as c:sp,disabled=raw_staff(c,session.get('account'))
  if disabled:session.clear();return redirect(url_for('login'))
  ep=request.endpoint
  if ep in ('change_password','mobile.home'):return
  if ep in ('main_sections','dashboard'):return redirect(staff_home(sp))
  need=STAFF_ENDPOINTS.get(ep)
  if need:
   if need not in sp:abort(403)
   if ep.startswith('settlements.'):
    g.staff_settlement_view=True
   return
  if authorize(ep,request.method,{k for k in sp if k in STAFF_EXTRA_KEYS}):
   g.staff_section=True;return   # explicitly granted manager-style section: pages treat this request as manager-like
  abort(403)

@app.errorhandler(403)
def forbidden_page(error):
 target=url_for('main_sections')
 if session.get('role')=='staff':
  with auth_db() as c:target=staff_home(raw_staff(c,session.get('account'))[0])
 return page('غير مسموح بفتح هذه الصفحة','''<div class="card"><p>هذه الصفحة غير متاحة لهذا الحساب.</p><a class="btn" href="{{target}}">العودة إلى الرئيسية</a></div>''',target=target),403

@app.route('/first-setup',methods=['GET','POST'])
def first_setup():
 if has_users():return redirect(url_for('login'))
 if request.remote_addr not in ('127.0.0.1','::1'):abort(403)
 error=''
 if request.method=='POST':
  manager=request.form.get('manager','');staff=request.form.get('staff','')
  if len(manager)<10 or len(staff)<10 or manager==staff:error='أدخل كلمتي مرور مختلفتين لا تقل كل منهما عن 10 أحرف.'
  else:
   with auth_db() as c:
    c.execute('INSERT OR IGNORE INTO app_users VALUES(?,?,?)',('manager','manager',generate_password_hash(manager)))
    c.execute('INSERT OR IGNORE INTO app_users VALUES(?,?,?)',('staff','staff',generate_password_hash(staff)))
    c.commit()
   flash('تم إنشاء حساب المدير والحساب المشترك للموظفين.');return redirect(url_for('login'))
 return page('التأسيس الأول: حسابات SMART','''<div class="card"><p>يتم إنشاء الحسابين مرة واحدة محليًا: المدير (manager)، وحساب الموظفين المشترك (staff). لا تستخدم كلمة مرور مكررة أو ضعيفة.</p>{% if error %}<div class="alert">{{error}}</div>{% endif %}<form method="post" class="fields"><div><label>كلمة مرور المدير</label><input type="password" name="manager" minlength="10" required></div><div><label>كلمة مرور الموظفين المشتركة</label><input type="password" name="staff" minlength="10" required></div><div><button class="btn">إنشاء الحسابين</button></div></form></div>''',error=error)

def login_accounts():
 """Accounts offered on the login page: the manager, the shared staff account, then custom accounts. Suspended ones are hidden."""
 out=[]
 with auth_db() as c:
  for r in c.execute("SELECT username,role FROM app_users ORDER BY CASE role WHEN 'manager' THEN 0 WHEN 'staff' THEN 1 ELSE 2 END,username").fetchall():
   if r['role']=='manager':out.append((r['username'],'المدير'))
   elif r['role']=='staff':
    if not raw_staff(c,r['username'])[1]:out.append((r['username'],'الموظفون (مشترك)'))
   elif not raw_perms(c,r['username'])[1]:out.append((r['username'],r['username']))
 return out

@app.route('/login',methods=['GET','POST'])
def login():
 if not has_users():return redirect(url_for('first_setup'))
 error=''
 accounts=login_accounts()
 if request.method=='POST':
  username=request.form.get('username','');password=request.form.get('password','')
  with auth_db() as c:account=c.execute('SELECT * FROM app_users WHERE username=?',(username,)).fetchone()
  if account and check_password_hash(account['password_hash'],password):
   if account['role'] in ('mills_manager','staff'):
    with auth_db() as c:disabled=(raw_perms(c,username)[1] if account['role']=='mills_manager' else raw_staff(c,username)[1])
    if disabled:return page('تسجيل الدخول','''<div class="card"><div class="alert">هذا الحساب موقوف. تواصل مع المدير.</div><a class="btn" href="{{url_for('login')}}">رجوع</a></div>''')
   session.clear();session.permanent=True;session['role']=account['role'];session['account']=username;session['pw_version']=hashlib.sha256(account['password_hash'].encode()).hexdigest()
   if 'Mobi' in request.headers.get('User-Agent',''):   # phones open the mobile mini version first
    with auth_db() as c:mp=get_perms(c,username,account['role'])
    if mobile_app.tabs_for(account['role'],mp):return redirect(url_for('mobile.home'))
   if account['role']=='staff':
    with auth_db() as c:sp,_=raw_staff(c,username)
    return redirect(url_for('allowances.select') if 'staff_custody' in sp else url_for('main_sections'))
   return redirect(url_for('main_sections'))
  error='اسم المستخدم أو كلمة المرور غير صحيحة.'
 return page('تسجيل الدخول','''<div class="card"><p>المدير: <code>manager</code> · الموظفون: <code>staff</code>. يستخدم الموظفون كلمة مرور مشتركة، ثم يختار كل شخص اسمه.</p>{% if error %}<div class="alert">{{error}}</div>{% endif %}<form method="post" class="fields"><div><label>الحساب</label><select name="username">{% for u,l in accounts %}<option value="{{u}}">{{l}}</option>{% endfor %}</select></div><div><label>كلمة المرور</label><input type="password" name="password" required></div><div><button class="btn">دخول</button></div></form></div>''',error=error,accounts=accounts)

@app.route('/logout',methods=['POST'])
def logout():
 session.clear();return redirect(url_for('login'))


def require_csrf():
 if not session.get('csrf_token') or not hmac.compare_digest(session['csrf_token'],request.form.get('csrf_token','')):abort(400)

def get_csrf():
 if not session.get('csrf_token'):session['csrf_token']=secrets.token_urlsafe(32)
 return session['csrf_token']

@app.route('/change-password',methods=['GET','POST'])
def change_password():
 username=session.get('account')
 if not username:abort(403)
 error=''
 if request.method=='POST':
  require_csrf()
  old=request.form.get('old_password','');new=request.form.get('new_password','');confirmation=request.form.get('confirm_password','')
  with auth_db() as c:
   account=c.execute('SELECT password_hash FROM app_users WHERE username=?',(username,)).fetchone()
   if not account or not check_password_hash(account['password_hash'],old):error='كلمة السر الحالية غير صحيحة.'
   elif len(new)<10 or new!=confirmation or old==new:error='كلمة السر الجديدة يجب أن تكون 10 أحرف على الأقل، مختلفة عن الحالية، ومطابقة للتأكيد.'
   else:
    new_hash=generate_password_hash(new)
    c.execute('UPDATE app_users SET password_hash=? WHERE username=?',(new_hash,username))
    c.commit();session.clear();flash('تم تغيير كلمة السر. سجّل الدخول من جديد.');return redirect(url_for('login'))
 return page('تغيير كلمة السر','''<div class="card"><p>تغيير كلمة سر الحساب الحالي: <strong>{{username}}</strong>. سيتم تسجيل خروج الجلسات القديمة بعد تغييرها.</p>{% if error %}<div class="alert">{{error}}</div>{% endif %}<form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><div><label>كلمة السر الحالية</label><input type="password" name="old_password" required></div><div><label>كلمة السر الجديدة</label><input type="password" name="new_password" minlength="10" required></div><div><label>تأكيد كلمة السر الجديدة</label><input type="password" name="confirm_password" minlength="10" required></div><div><button class="btn">تغيير كلمة السر</button></div></form></div>''',username=username,error=error,token=get_csrf())

@app.route('/manager/users',methods=['GET','POST'])
def manage_users():
 if session.get('role')!='manager':abort(403)
 error=''
 if request.method=='POST':
  require_csrf()
  action=request.form.get('action','');name=request.form.get('username','').strip()
  perms,perm_error=pack_perms(request.form)
  with auth_db() as c:
   if action.startswith('staff_'):
    sacct=c.execute("SELECT username FROM app_users WHERE role='staff' LIMIT 1").fetchone()
    if not sacct:abort(404)
    sname=sacct['username'];sp,sdis=raw_staff(c,sname)
    if action=='staff_perms':
     chosen=[k for k in STAFF_KEYS if request.form.get('perm_'+k)]
     extra=[k for k in STAFF_EXTRA_KEYS if request.form.get('perm_'+k)]
     if any(perm_section(k)+'_view' not in extra for k in extra):error='صلاحيات التعديل والإضافة والحذف تتطلب تشغيل القسم نفسه.'
     else:
      c.execute('INSERT OR REPLACE INTO user_permissions(username,perms) VALUES(?,?)',(sname,','.join(chosen+extra+(['disabled'] if sdis else []))));c.commit();flash('تم حفظ صلاحيات الموظفين');return redirect(url_for('manage_users'))
    elif action=='staff_toggle':
     c.execute('INSERT OR REPLACE INTO user_permissions(username,perms) VALUES(?,?)',(sname,','.join([k for k in STAFF_KEYS+STAFF_EXTRA_KEYS if k in sp]+([] if sdis else ['disabled']))));c.commit()
     flash('تم تفعيل حساب الموظفين' if sdis else 'تم إيقاف حساب الموظفين');return redirect(url_for('manage_users'))
    elif action=='staff_password':
     pw=request.form.get('password','')
     if len(pw)<10:error='كلمة السر الجديدة 10 أحرف على الأقل.'
     else:
      c.execute('UPDATE app_users SET password_hash=? WHERE username=?',(generate_password_hash(pw),sname));c.commit();flash('تم تغيير كلمة سر الموظفين وإنهاء جلساتهم.');return redirect(url_for('manage_users'))
    else:abort(400)
   elif action=='create':
    pw=request.form.get('password','');confirm=request.form.get('confirm','')
    if not USERNAME_RE.match(name) or name.lower() in ('manager','staff'):error='اسم المستخدم: 3 إلى 30 حرفًا إنجليزيًا أو أرقامًا (يبدأ بحرف)، ولا يمكن استخدام manager أو staff.'
    elif len(pw)<10 or pw!=confirm:error='كلمة السر 10 أحرف على الأقل ويجب أن تطابق التأكيد.'
    elif perm_error:error=perm_error
    elif c.execute('SELECT 1 FROM app_users WHERE lower(username)=lower(?)',(name,)).fetchone():error='اسم المستخدم موجود بالفعل.'
    else:
     c.execute('INSERT INTO app_users VALUES(?,?,?)',(name,'mills_manager',generate_password_hash(pw)))
     c.execute('INSERT OR REPLACE INTO user_permissions(username,perms) VALUES(?,?)',(name,','.join(perms)))
     c.commit();flash('تم إنشاء الحساب: '+name);return redirect(url_for('manage_users'))
   else:
    acct=c.execute('SELECT role FROM app_users WHERE username=?',(name,)).fetchone()
    if not acct or acct['role']!='mills_manager':abort(404)
    row=c.execute('SELECT perms FROM user_permissions WHERE username=?',(name,)).fetchone()
    stored=[p for p in ((row['perms'] if row else '') or '').split(',') if p]
    keep=['disabled'] if 'disabled' in stored else []
    if action=='perms':
     if perm_error:error=perm_error
     else:
      c.execute('INSERT OR REPLACE INTO user_permissions(username,perms) VALUES(?,?)',(name,','.join(perms+keep)));c.commit();flash('تم حفظ صلاحيات '+name);return redirect(url_for('manage_users'))
    elif action=='toggle':
     stored=[p for p in stored if p!='disabled'] if keep else stored+['disabled']
     c.execute('INSERT OR REPLACE INTO user_permissions(username,perms) VALUES(?,?)',(name,','.join(stored)));c.commit()
     flash(('تم إيقاف الحساب ' if not keep else 'تم تفعيل الحساب ')+name);return redirect(url_for('manage_users'))
    elif action=='password':
     pw=request.form.get('password','')
     if len(pw)<10:error='كلمة السر الجديدة 10 أحرف على الأقل.'
     else:
      c.execute('UPDATE app_users SET password_hash=? WHERE username=?',(generate_password_hash(pw),name));c.commit();flash('تم تغيير كلمة سر '+name+' وإنهاء جلساته.');return redirect(url_for('manage_users'))
    elif action=='delete':
     c.execute('DELETE FROM app_users WHERE username=?',(name,));c.execute('DELETE FROM user_permissions WHERE username=?',(name,));c.commit();flash('تم حذف الحساب '+name);return redirect(url_for('manage_users'))
    else:abort(400)
 with auth_db() as c:
  srow=c.execute("SELECT username FROM app_users WHERE role='staff' LIMIT 1").fetchone()
  staff=None
  if srow:
   sp,sd=raw_staff(c,srow['username']);staff={'name':srow['username'],'perms':sp,'disabled':sd}
  users=[]
  for r in c.execute("SELECT username FROM app_users WHERE role='mills_manager' ORDER BY username"):
   p,d=raw_perms(c,r['username']);users.append({'name':r['username'],'perms':p,'disabled':d})
 return page('المستخدمون والصلاحيات','''{% macro boxes(sel,groups=none) %}{% for gname,items in (groups or perm_groups) %}<fieldset style="border:1px solid #d9e2ec;border-radius:8px;margin:6px 0;padding:6px 12px"><legend><b>{{gname}}</b></legend>{% for k,label in items %}<label style="display:block"><input type="checkbox" name="perm_{{k}}" value="1" data-sec="{{k.split('_')[0]}}" {{'data-view="1"'|safe if k.endswith('_view')}} {{'checked' if k in sel}}> {{label}}</label>{% endfor %}</fieldset>{% endfor %}{% endmacro %}
<div class="card"><p>أنشئ حسابًا وشغّل له الأقسام التي يحتاجها فقط. كل قسم له زر «تشغيل القسم» (الوصول والعرض) وصلاحيات تعديل منفصلة. الأقسام المطفأة تختفي من قوائمه وتُرفض عند فتحها. إعدادات السيرفر والنسخ الاحتياطي وشاشة المستخدمين للمدير فقط.</p>{% if error %}<div class="alert">{{error}}</div>{% endif %}<form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="create"><div><label>اسم المستخدم</label><input name="username" required pattern="[A-Za-z][A-Za-z0-9_.-]{2,29}" autocomplete="off"></div><div><label>كلمة السر (10 أحرف على الأقل)</label><input type="password" name="password" minlength="10" required autocomplete="new-password"></div><div><label>تأكيد كلمة السر</label><input type="password" name="confirm" minlength="10" required autocomplete="new-password"></div><div style="grid-column:1/-1">{{ boxes([]) }}</div><div><button class="btn">إنشاء الحساب</button></div></form></div>
<div class="card"><h2>المدير <small>(manager)</small></h2><p class="muted">كل الأقسام وكل الصلاحيات، ولا تتغير.</p></div>
{% if staff %}<div class="card"><h2>الموظفون (حساب مشترك) <small>({{staff.name}}) <span class="{{'negative' if staff.disabled else ''}}">{{'موقوف' if staff.disabled else 'مفعّل'}}</span></small></h2><form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="staff_perms"><input type="hidden" name="username" value="{{staff.name}}"><div style="grid-column:1/-1"><fieldset style="border:1px solid #d9e2ec;border-radius:8px;margin:6px 0;padding:6px 12px"><legend><b>{{staff_group[0]}}</b></legend>{% for k,label in staff_group[1] %}<label style="display:block"><input type="checkbox" name="perm_{{k}}" value="1" {{'checked' if k in staff.perms}}> {{label}}</label>{% endfor %}</fieldset></div><div style="grid-column:1/-1"><p class="muted">أقسام إضافية للحساب المشترك (مطفأة افتراضيًا). كل من يعرف كلمة السر المشتركة سيصل إليها:</p>{{ boxes(staff.perms,staff_extra_groups) }}</div><div><button class="btn">حفظ صلاحيات الموظفين</button></div></form><form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="staff_password"><input type="hidden" name="username" value="{{staff.name}}"><div><label>كلمة سر جديدة للموظفين</label><input type="password" name="password" minlength="10" required autocomplete="new-password"></div><div><button class="btn secondary">تغيير كلمة السر</button></div></form><form method="post" style="display:inline"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="staff_toggle"><input type="hidden" name="username" value="{{staff.name}}"><button class="btn secondary">{{'تفعيل الحساب' if staff.disabled else 'إيقاف الحساب'}}</button></form></div>{% endif %}
{% for u in users %}<div class="card"><h2>{{u.name}} <small class="{{'negative' if u.disabled else ''}}">({{'موقوف' if u.disabled else 'مفعّل'}})</small></h2><form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="perms"><input type="hidden" name="username" value="{{u.name}}"><div style="grid-column:1/-1">{{ boxes(u.perms) }}</div><div><button class="btn">حفظ الصلاحيات</button></div></form><form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="password"><input type="hidden" name="username" value="{{u.name}}"><div><label>كلمة سر جديدة</label><input type="password" name="password" minlength="10" required autocomplete="new-password"></div><div><button class="btn secondary">تغيير كلمة السر</button></div></form><form method="post" style="display:inline"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="toggle"><input type="hidden" name="username" value="{{u.name}}"><button class="btn secondary">{{'تفعيل الحساب' if u.disabled else 'إيقاف الحساب'}}</button></form> <form method="post" style="display:inline" onsubmit="return confirm('حذف هذا الحساب نهائيًا؟')"><input type="hidden" name="csrf_token" value="{{token}}"><input type="hidden" name="action" value="delete"><input type="hidden" name="username" value="{{u.name}}"><button class="btn secondary">حذف الحساب</button></form></div>{% else %}<div class="card"><p class="muted">لا توجد حسابات بصلاحيات بعد.</p></div>{% endfor %}
<script>document.querySelectorAll('input[data-view]').forEach(function(v){var f=v.form;function sync(){f.querySelectorAll('input[data-sec="'+v.dataset.sec+'"]').forEach(function(o){if(o!==v){o.disabled=!v.checked;if(!v.checked)o.checked=false}})}v.addEventListener('change',sync);sync()})</script>''',users=users,staff=staff,staff_group=STAFF_GROUP,staff_extra_groups=STAFF_EXTRA_GROUPS,perm_groups=PERM_GROUPS,error=error,token=get_csrf())

@app.route('/manager/server-settings',methods=['GET','POST'])
def server_settings():
 if session.get('role')!='manager':abort(403)
 cfg=load_settings();error=''
 if request.method=='POST':
  require_csrf()
  try:
   ip=str(ipaddress.ip_address(request.form.get('public_ip','').strip()))
   port=int(request.form.get('port','0'))
   if port<1024 or port>65535:raise ValueError()
  except ValueError:error='أدخل عنوان IPv4/IPv6 صالح ومنفذ بين 1024 و65535.'
  else:
   cfg={'host':'0.0.0.0','port':port,'public_ip':ip}
   tmp=CONFIG.with_suffix('.tmp');tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2),encoding='utf8');tmp.replace(CONFIG)
   flash('تم حفظ عنوان السيرفر. إعادة تشغيل خدمة SMART مطلوبة لتفعيل تغيير المنفذ. ويجب تحديث عنوان الاتصال على أجهزة العملاء.')
   return redirect(url_for('server_settings'))
 return page('إعدادات السيرفر والنسخ الاحتياطي','''<div class="card"><p>البرنامج يعمل على السيرفر فقط، وقاعدة <code>smart.db</code> لا تُنسخ إلى أجهزة العملاء. عنوان الاتصال الحالي: <code>http://{{cfg.public_ip}}:{{cfg.port}}</code></p>{% if error %}<div class="alert">{{error}}</div>{% endif %}<form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{token}}"><div><label>عنوان IP السيرفر (للاتصال من العملاء)</label><input name="public_ip" value="{{cfg.public_ip}}" required></div><div><label>المنفذ Port</label><input name="port" type="number" min="1024" max="65535" value="{{cfg.port}}" required></div><div><button class="btn">حفظ إعدادات الاتصال</button></div></form><p class="muted">لا يغير هذا الإعداد IP كارت الشبكة في Windows. ثبّت العنوان في Windows أو الراوتر أولًا. تغيير المنفذ يتطلب إعادة تشغيل السيرفر وضبط Windows Firewall.</p></div><div class="card"><h2>النسخ الاحتياطي عند الطلب</h2><p>حمّل نسخة SQLite سليمة من قاعدة <code>smart.db</code> إلى جهازك عبر المتصفح.</p><form action="{{url_for('download_backup')}}" method="post"><input type="hidden" name="csrf_token" value="{{token}}"><button class="btn">إنشاء وتنزيل نسخة احتياطية</button></form></div>''',cfg=cfg,error=error,token=get_csrf())

@app.route('/manager/download-backup',methods=['POST'])
def download_backup():
 if session.get('role')!='manager':abort(403)
 require_csrf()
 # Online SQLite backup: works with concurrent clients without copying a partial WAL file.
 memory=io.BytesIO()
 import tempfile
 with tempfile.TemporaryDirectory(prefix='smart_backup_') as folder:
  target=Path(folder)/'smart.db'
  source=sqlite3.connect(f'file:{(ROOT/"smart.db").as_posix()}?mode=ro',uri=True,timeout=30)
  try:
   with sqlite3.connect(str(target)) as dest:source.backup(dest,pages=1000,sleep=0.05)
  finally:source.close()
  with sqlite3.connect(str(target)) as check:
   if check.execute('PRAGMA integrity_check').fetchone()[0]!='ok':abort(500)
  memory.write(target.read_bytes())
 memory.seek(0)
 return send_file(memory,mimetype='application/vnd.sqlite3',as_attachment=True,download_name='smart_backup_'+time.strftime('%Y%m%d_%H%M%S')+'.db')

# SMART_LUXOR_STAFF_MILLS_V1: strict routing and password-version checks.
class ProtectedMills:
 def __init__(self, app):
  self.app = app
 def __call__(self, environ, start_response):
  with app.request_context(environ):
   sess = app.session_interface.open_session(app, request)
   role = sess.get('role') if sess else None
   username = sess.get('account') if sess else None
   if not has_users() or role not in ('manager', 'staff', 'mills_manager') or not username:
    return Response('Access denied', status=403)(environ, start_response)
   with auth_db() as c:
    account = c.execute('SELECT role,password_hash FROM app_users WHERE username=?', (username,)).fetchone()
    perms = get_perms(c, username, role) if account else set()
   if role == 'mills_manager' and 'mills_view' not in perms:
    return Response('Access denied', status=403)(environ, start_response)
   if (not account or account['role'] != role or not
       hmac.compare_digest(sess.get('pw_version',''),
         hashlib.sha256(account['password_hash'].encode()).hexdigest())):
    return Response('Session expired', status=403)(environ, start_response)
   if role == 'staff' and 'staff_mills' not in perms:
    return Response('Access denied', status=403)(environ, start_response)
   if role == 'staff':
    path = environ.get('PATH_INFO', '/')
    method = environ.get('REQUEST_METHOD', 'GET').upper()
    # Luxor staff may view AND export only these 3 read-only pages (same data, no mutation).
    # The dashboard is Luxor-only for staff; the national province ranking and its export stay manager-only.
    read_pages = ('/', '/transactions', '/alerts', '/duplicates',
                  '/export/transactions.csv', '/export/alerts.csv', '/export/duplicates.xlsx',
                  '/export/mills-monthly.xlsx', '/export/cards-daily.xlsx')
    if path == '' and method in ('GET', 'HEAD'):
     return Response('', status=302, headers={'Location':'/mills-analytics/'})(environ, start_response)
    # The month/region switcher in the shared page header posts here from every page staff can see
    # (including the 3 above); region is forced to Luxor server-side in current_region() regardless
    # of what is posted, so allowing the post does not let staff see another governorate.
    if not ((method in ('GET', 'HEAD') and (path in read_pages or path.startswith('/static/')))
            or (method == 'POST' and path in ('/select-month', '/select-region'))):
     return Response('Access denied: read-only Luxor analytics', status=403,
                     content_type='text/plain; charset=utf-8')(environ, start_response)
  # Trusted, server-verified role; never accept it from client request headers.
  environ['smart.account'] = username
  environ['smart.role'] = role
  environ['smart.perms'] = ','.join(sorted(perms))
  environ['smart.nav'] = json.dumps(nav_payload(perms if role != 'staff' else {k for k in perms if k in STAFF_EXTRA_KEYS}))
  return self.app(environ, start_response)

class ProtectedMerchants:
 # SMART_MERCHANTS_V1: manager, or a custom account granted merchants_view. Staff never.
 def __init__(self, wsgi):
  self.app = wsgi
 def __call__(self, environ, start_response):
  with app.request_context(environ):
   sess = app.session_interface.open_session(app, request)
   role = sess.get('role') if sess else None
   username = sess.get('account') if sess else None
   if not has_users() or role not in ('manager', 'mills_manager', 'staff') or not username:
    return Response('Access denied', status=403)(environ, start_response)
   with auth_db() as c:
    account = c.execute('SELECT role,password_hash FROM app_users WHERE username=?', (username,)).fetchone()
    perms = get_perms(c, username, role) if account else set()
   if (not account or account['role'] != role or not
       hmac.compare_digest(sess.get('pw_version',''),
         hashlib.sha256(account['password_hash'].encode()).hexdigest())):
    return Response('Session expired', status=403)(environ, start_response)
   if role in ('mills_manager', 'staff') and 'merchants_view' not in perms:
    return Response('Access denied', status=403)(environ, start_response)
   environ['smart.account'] = username
   environ['smart.role'] = role
   environ['smart.perms'] = ','.join(sorted(perms))
   environ['smart.nav'] = json.dumps(nav_payload(perms if role != 'staff' else {k for k in perms if k in STAFF_EXTRA_KEYS}))
   return self.app(environ, start_response)

application=DispatcherMiddleware(app,{'/mills-analytics':ProtectedMills(mills.app),'/merchant-system':ProtectedMerchants(merchant.app)})
if __name__=='__main__':
 from werkzeug.serving import run_simple
 from waitress import serve
 cfg=load_settings()
 print(f"SMART Server -> http://{cfg['public_ip']}:{cfg['port']}",flush=True)
 serve(application,host=cfg['host'],port=cfg['port'],threads=8)
