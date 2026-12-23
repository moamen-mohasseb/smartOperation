"""SMART unified: distinct DBs and route namespaces; login shared by modules."""
import os,sqlite3,secrets,json,ipaddress,io,time,hmac,hashlib,re
from smart.config import AppConfig
from smart.domain.auth.policies import (
    PERM_GROUPS,PERM_KEYS,perm_section,nav_payload,visible_sections,authorize,readonly_section,
    STAFF_GROUP,STAFF_KEYS,STAFF_ENDPOINTS,STAFF_EXTRA_GROUPS,STAFF_EXTRA_KEYS,
)
from smart.domain.auth.rules import (
    USERNAME_RE,pack_permissions,staff_home_target,
)
from smart.infrastructure.db.auth_repo import SQLiteAuthRepo,ensure_auth_schema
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
_CFG=AppConfig.from_root(ROOT)
CONFIG=_CFG.network_config_path
def load_settings():
 s=AppConfig.from_root(ROOT).server
 return {'host':s.host,'port':s.port,'public_ip':s.public_ip}

from mills_app import app as mills
mills.create_mills_app(str(ROOT/'mills_app'/'templates'),str(ROOT/'mills_app'/'static'))
from merchant_app import app as merchant
merchant.create_merchant_app(template_dir=str(ROOT/'merchant_app'/'templates'))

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

from smart.infrastructure.db.sqlite_uow import open_sqlite
from smart.infrastructure.storage.sqlite_backup import cleanup_backup_dir, create_verified_backup
from smart.interfaces.web.csrf import get_csrf_token, require_csrf_token
from smart.interfaces.web.subapp_auth import ProtectedSubApp

@contextmanager
def auth_db():
 c=open_sqlite(DB,timeout_seconds=30)
 try:
  ensure_auth_schema(c)
  c.commit()
  yield c
  c.commit()
 except BaseException:
  c.rollback();raise
 finally:c.close()

def has_users():
 with auth_db() as c:return SQLiteAuthRepo(c).has_users()

# SMART_SECTIONS_V1: every section can be switched on/off per custom account (role 'mills_manager' is kept
# in the database for compatibility and now simply means "account with chosen section permissions").
def raw_perms(c,username):
 """(permissions, disabled) exactly as stored; accounts created before the sections screen keep mills access."""
 return SQLiteAuthRepo(c).get_raw_user_perms(username)

def raw_staff(c,username):
 """(enabled staff screens, disabled) for the shared staff account; no row means everything on (old behaviour)."""
 return SQLiteAuthRepo(c).get_raw_staff_perms(username)

def staff_home(sp):
 kind,target=staff_home_target(sp)
 return url_for(target) if kind=='endpoint' else target

def get_perms(c,username,role):
 perms,_=SQLiteAuthRepo(c).effective_perms(username,role)
 return perms

def pack_perms(form):
 return pack_permissions(form)

def current_perms():
 if hasattr(g,'_auth_perms'):
  return set(g._auth_perms)
 role=session.get('role')
 if role=='manager':return set(PERM_KEYS)
 if role in ('mills_manager','staff') and session.get('account'):
  with auth_db() as c:return get_perms(c,session['account'],role)
 return set()

mobile_app.setup(mills,settlements_module,DB,current_perms)

@app.context_processor
def nav_context():
 role=session.get('role');perms=set();staff_perms=set()
 if role=='manager':perms=set(PERM_KEYS)
 elif role=='mills_manager' and session.get('account'):
  if hasattr(g,'_auth_perms'):perms=set(g._auth_perms)
  else:
   with auth_db() as c:perms=get_perms(c,session['account'],'mills_manager')
 ro=readonly_section(request.endpoint,perms) if role=='mills_manager' else None
 if role=='staff' and session.get('account'):
  if hasattr(g,'_staff_perms'):staff_perms=set(g._staff_perms)
  else:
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
 role=session.get('role');username=session.get('account')
 # Single DB snapshot per request — reused by nav_context() and current_perms().
 if username:
  with auth_db() as c:
   snap=SQLiteAuthRepo(c).load_auth_snapshot(username,role)
  current=snap['account']
  if not current or current['role']!=role or not hmac.compare_digest(session.get('pw_version',''),hashlib.sha256(current['password_hash'].encode()).hexdigest()):
   session.clear();return redirect(url_for('login'))
  if role in ('mills_manager','staff') and snap['disabled']:
   session.clear();return redirect(url_for('login'))
  loaded_perms=snap['perms']
 else:
  loaded_perms=set(PERM_KEYS) if role=='manager' else set()

 if role=='manager':
  g._auth_perms=set(PERM_KEYS)
  g.section_perms=set(PERM_KEYS)
  return
 if role=='mills_manager':
  g._auth_perms=set(loaded_perms)
  g.section_perms=set(loaded_perms)
  ep=request.endpoint
  if ep in ('change_password','mobile.home'):return
  if ep=='main_sections':
   secs=visible_sections(loaded_perms)
   return redirect(secs[0]['url']) if len(secs)==1 else None
  if not authorize(ep,request.method,loaded_perms):abort(403)
  return
 if role=='staff':
  g._staff_perms=set(loaded_perms)
  g._auth_perms=set(loaded_perms)
  g.section_perms=set()
  ep=request.endpoint
  if ep in ('change_password','mobile.home'):return
  if ep in ('main_sections','dashboard'):return redirect(staff_home(loaded_perms))
  need=STAFF_ENDPOINTS.get(ep)
  if need:
   if need not in loaded_perms:abort(403)
   if ep.startswith('settlements.'):
    g.staff_settlement_view=True
   return
  if authorize(ep,request.method,{k for k in loaded_perms if k in STAFF_EXTRA_KEYS}):
   g.staff_section=True;return
  abort(403)

@app.errorhandler(403)
def forbidden_page(error):
 target=url_for('main_sections')
 if session.get('role')=='staff':
  with auth_db() as c:target=staff_home(raw_staff(c,session.get('account'))[0])
 return page('غير مسموح بفتح هذه الصفحة','admin/forbidden_page.html',target=target),403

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
 return page('التأسيس الأول: حسابات SMART','admin/first_setup.html',error=error)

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
    if disabled:return page('تسجيل الدخول','admin/login_2.html')
   session.clear();session.permanent=True;session['role']=account['role'];session['account']=username;session['pw_version']=hashlib.sha256(account['password_hash'].encode()).hexdigest();session['csrf_token']=secrets.token_urlsafe(32)
   if 'Mobi' in request.headers.get('User-Agent',''):   # phones open the mobile mini version first
    with auth_db() as c:mp=get_perms(c,username,account['role'])
    if mobile_app.tabs_for(account['role'],mp):return redirect(url_for('mobile.home'))
   if account['role']=='staff':
    with auth_db() as c:sp,_=raw_staff(c,username)
    return redirect(url_for('allowances.select') if 'staff_custody' in sp else url_for('main_sections'))
   return redirect(url_for('main_sections'))
  error='اسم المستخدم أو كلمة المرور غير صحيحة.'
 return page('تسجيل الدخول','admin/login.html',error=error,accounts=accounts)

@app.route('/logout',methods=['POST'])
def logout():
 require_csrf()
 session.clear();return redirect(url_for('login'))


def require_csrf():
 require_csrf_token(session_key='csrf_token',form_field='csrf_token')

def get_csrf():
 return get_csrf_token('csrf_token')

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
 return page('تغيير كلمة السر','admin/change_password.html',username=username,error=error,token=get_csrf())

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
 return page('المستخدمون والصلاحيات','admin/manage_users.html',users=users,staff=staff,staff_group=STAFF_GROUP,staff_extra_groups=STAFF_EXTRA_GROUPS,perm_groups=PERM_GROUPS,error=error,token=get_csrf())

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
 return page('إعدادات السيرفر والنسخ الاحتياطي','admin/server_settings.html',cfg=cfg,error=error,token=get_csrf())

@app.route('/manager/download-backup',methods=['POST'])
def download_backup():
 if session.get('role')!='manager':abort(403)
 require_csrf()
 # Online SQLite backup streamed from temp file (avoids loading ~473 MB into RAM).
 try:
  temp_dir,target=create_verified_backup(ROOT/'smart.db',pages=1000,sleep=0.05)
 except RuntimeError:
  abort(500)
 response=send_file(target,mimetype='application/vnd.sqlite3',as_attachment=True,download_name='smart_backup_'+time.strftime('%Y%m%d_%H%M%S')+'.db')
 response.call_on_close(lambda:cleanup_backup_dir(temp_dir))
 return response

def _load_account_and_perms(username,role):
 with auth_db() as c:
  account=c.execute('SELECT role,password_hash FROM app_users WHERE username=?',(username,)).fetchone()
  perms=get_perms(c,username,role) if account else set()
 return (dict(account) if account else None),perms

def _mills_staff_guard(environ,role,username,perms):
 if role!='staff':
  return None
 path=environ.get('PATH_INFO','/')
 method=environ.get('REQUEST_METHOD','GET').upper()
 read_pages=('/','/transactions','/alerts','/duplicates',
             '/export/transactions.csv','/export/alerts.csv','/export/duplicates.xlsx',
             '/export/mills-monthly.xlsx','/export/cards-daily.xlsx')
 if path=='' and method in ('GET','HEAD'):
  return Response('',status=302,headers={'Location':'/mills-analytics/'})
 if not ((method in ('GET','HEAD') and (path in read_pages or path.startswith('/static/')))
         or (method=='POST' and path in ('/select-month','/select-region'))):
  return Response('Access denied: read-only Luxor analytics',status=403,
                  content_type='text/plain; charset=utf-8')
 return None

def _mills_perm_ok(role,perms):
 if role=='mills_manager':return 'mills_view' in perms
 if role=='staff':return 'staff_mills' in perms
 return True

def _merchants_perm_ok(role,perms):
 if role in ('mills_manager','staff'):return 'merchants_view' in perms
 return True

def ProtectedMills(wsgi_app):
 return ProtectedSubApp(app,wsgi_app,has_users_fn=has_users,load_account_and_perms_fn=_load_account_and_perms,
                        nav_payload_fn=nav_payload,staff_extra_keys=STAFF_EXTRA_KEYS,
                        allowed_roles=('manager','staff','mills_manager'),
                        required_perm_for_role=_mills_perm_ok,extra_guard=_mills_staff_guard)

def ProtectedMerchants(wsgi_app):
 return ProtectedSubApp(app,wsgi_app,has_users_fn=has_users,load_account_and_perms_fn=_load_account_and_perms,
                        nav_payload_fn=nav_payload,staff_extra_keys=STAFF_EXTRA_KEYS,
                        allowed_roles=('manager','mills_manager','staff'),
                        required_perm_for_role=_merchants_perm_ok)

application=DispatcherMiddleware(app,{'/mills-analytics':ProtectedMills(mills.app),'/merchant-system':ProtectedMerchants(merchant.app)})
if __name__=='__main__':
 from werkzeug.serving import run_simple
 from waitress import serve
 cfg=load_settings()
 print(f"SMART Server -> http://{cfg['public_ip']}:{cfg['port']}",flush=True)
 serve(application,host=cfg['host'],port=cfg['port'],threads=8)
