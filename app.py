# -*- coding: utf-8 -*-
"""SMART employee monthly evaluation - local Flask + SQLite."""
import csv, io, json, os, sqlite3
from datetime import datetime
from flask import Flask, Response, abort, flash, redirect, render_template, render_template_string, request, send_from_directory, url_for

from smart.domain.evaluation.rules import (
    compute_evaluation_percent,
    compute_kpi_average,
    compute_kpi_result,
    compute_legacy_review_score,
    rating_label,
    validate_category_weights,
    validate_evaluation_period,
)
from smart.domain.errors import ValidationError
from smart.infrastructure.db.evaluation_repo import SQLiteEvaluationRepo
from smart.infrastructure.db.sqlite_uow import open_sqlite
from smart.interfaces.web.csrf import get_csrf_token, require_csrf_token

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'smart.db')
app = Flask(__name__, template_folder=os.path.join(BASE, 'templates'), static_folder=os.path.join(BASE, 'static'))
app.secret_key = os.environ.get('SMART_SECRET', 'smart-local-evaluation-2026')


@app.context_processor
def inject_csrf_token():
    return {'csrf_token': get_csrf_token('csrf_token')}


def _check_csrf():
    require_csrf_token(session_key='csrf_token', form_field='csrf_token', fallback_fields=('csrf',))


def page(title, body, **kw):
    kw.setdefault('csrf_token', get_csrf_token('csrf_token'))
    rendered_body = render_template_string(body, **kw)
    return render_template('base.html', title=title, subtitle=kw.get('subtitle', ''), body=rendered_body)


def conn():
    return open_sqlite(DB, timeout_seconds=30)

def init():
    with conn() as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS roles(id INTEGER PRIMARY KEY,name TEXT NOT NULL UNIQUE,department TEXT);
        CREATE TABLE IF NOT EXISTS employees(id INTEGER PRIMARY KEY,name TEXT NOT NULL,role_id INTEGER NOT NULL,branch TEXT,active INTEGER NOT NULL DEFAULT 1,FOREIGN KEY(role_id) REFERENCES roles(id));
        CREATE TABLE IF NOT EXISTS criteria(id INTEGER PRIMARY KEY,role_id INTEGER NOT NULL,category TEXT NOT NULL,title TEXT NOT NULL,description TEXT NOT NULL DEFAULT '',weight REAL NOT NULL DEFAULT 0,active INTEGER NOT NULL DEFAULT 1,FOREIGN KEY(role_id) REFERENCES roles(id));
        CREATE TABLE IF NOT EXISTS evaluations(id INTEGER PRIMARY KEY,employee_id INTEGER NOT NULL,year INTEGER NOT NULL,month INTEGER NOT NULL,overall_note TEXT DEFAULT '',updated_at TEXT NOT NULL,UNIQUE(employee_id,year,month),FOREIGN KEY(employee_id) REFERENCES employees(id));
        CREATE TABLE IF NOT EXISTS scores(id INTEGER PRIMARY KEY,evaluation_id INTEGER NOT NULL,criterion_id INTEGER,category TEXT NOT NULL,title TEXT NOT NULL,weight REAL NOT NULL,rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),note TEXT DEFAULT '',FOREIGN KEY(evaluation_id) REFERENCES evaluations(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS legacy_reviews(id INTEGER PRIMARY KEY,employee_id INTEGER NOT NULL,year INTEGER NOT NULL,half INTEGER NOT NULL,category TEXT NOT NULL,date_text TEXT,source_file TEXT,UNIQUE(employee_id,year,half,category));
        CREATE TABLE IF NOT EXISTS legacy_items(id INTEGER PRIMARY KEY,review_id INTEGER NOT NULL,title TEXT NOT NULL,weight REAL NOT NULL,rating REAL NOT NULL,included INTEGER NOT NULL,FOREIGN KEY(review_id) REFERENCES legacy_reviews(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS performance_goals(id INTEGER PRIMARY KEY,employee_id INTEGER NOT NULL,title TEXT NOT NULL,description TEXT NOT NULL DEFAULT '',unit TEXT NOT NULL DEFAULT 'عدد',direction TEXT NOT NULL DEFAULT 'up',target REAL NOT NULL,weight REAL NOT NULL DEFAULT 1,active INTEGER NOT NULL DEFAULT 1,FOREIGN KEY(employee_id) REFERENCES employees(id));
        CREATE TABLE IF NOT EXISTS goal_values(id INTEGER PRIMARY KEY,goal_id INTEGER NOT NULL,year INTEGER NOT NULL,month INTEGER NOT NULL,actual REAL NOT NULL,note TEXT NOT NULL DEFAULT '',UNIQUE(goal_id,year,month),FOREIGN KEY(goal_id) REFERENCES performance_goals(id));''')
        if not c.execute('SELECT 1 FROM roles LIMIT 1').fetchone():
            with open(os.path.join(BASE,'seed.json'),encoding='utf-8') as f: seed=json.load(f)
            for name,v in seed['roles'].items():
                cur=c.execute('INSERT INTO roles(name,department) VALUES(?,?)',(name,v['department']));rid=cur.lastrowid
                for cr in v['criteria']:
                    c.execute('INSERT INTO criteria(role_id,category,title,description,weight) VALUES(?,?,?,?,?)',(rid,cr['category'],cr['title'],cr['description'],cr['weight']))
            for e in seed['employees']:
                rid=c.execute('SELECT id FROM roles WHERE name=?',(e['role'],)).fetchone()['id']
                c.execute('INSERT INTO employees(name,role_id,branch) VALUES(?,?,?)',(e['name'],rid,e['branch']))
        # Import original half-year scores as a separate immutable source register.
        if not c.execute('SELECT 1 FROM legacy_reviews LIMIT 1').fetchone():
            source_path=os.path.join(BASE,'legacy_scores.json')
            if os.path.exists(source_path):
                with open(source_path,encoding='utf8') as f: entries=json.load(f)
                for entry in entries:
                    emp=c.execute('SELECT id FROM employees WHERE name=?',(entry['employee'],)).fetchone()
                    if not emp:continue
                    rv=c.execute('INSERT OR IGNORE INTO legacy_reviews(employee_id,year,half,category,date_text,source_file) VALUES(?,?,?,?,?,?)',(emp['id'],entry['year'],entry['half'],entry['category'],entry['date_text'],entry['source']))
                    rv_id=c.execute('SELECT id FROM legacy_reviews WHERE employee_id=? AND year=? AND half=? AND category=?',(emp['id'],entry['year'],entry['half'],entry['category'])).fetchone()['id']
                    if not c.execute('SELECT 1 FROM legacy_items WHERE review_id=?',(rv_id,)).fetchone():
                        c.executemany('INSERT INTO legacy_items(review_id,title,weight,rating,included) VALUES(?,?,?,?,?)',[(rv_id,x['title'],x['weight'],x['rating'],int(x['included'])) for x in entry['items']])
        c.execute('INSERT OR IGNORE INTO settings VALUES(?,?)',('functional_weight','50'))
        c.execute('INSERT OR IGNORE INTO settings VALUES(?,?)',('personal_weight','50'))

def weights(c):
    return SQLiteEvaluationRepo(c).get_weights()

def percent(scores, w):
    return compute_evaluation_percent(scores, w)

@app.route('/evaluation-dashboard')
def dashboard():
    now=datetime.now();year=int(request.args.get('year',now.year))
    with conn() as c:
        repo=SQLiteEvaluationRepo(c)
        emps=c.execute('SELECT count(*) n FROM employees WHERE active=1').fetchone()['n']
        roles=c.execute('SELECT count(*) n FROM roles').fetchone()['n']
        entries=repo.list_evaluations_for_year(year)
        scores_map=repo.scores_by_evaluation_ids([int(e['id']) for e in entries])
        ew=repo.get_weights();calculated=[];permonth={m:[] for m in range(1,13)}
        for e in entries:
            val=percent(scores_map.get(int(e['id']),[]),ew)[1]
            if val is not None:calculated.append((e,val));permonth[e['month']].append(val)
        overall=round(sum(v for _,v in calculated)/len(calculated),1) if calculated else None
        recent=calculated[:12]
    chart=[(m,round(sum(v)/len(v),1) if v else None) for m,v in permonth.items()]
    return page('لوحة التحكم','''<form class="fields noprint" method="get"><div><label>السنة</label><input type="number" name="year" min="2020" max="2100" value="{{year}}"></div><div><button class="btn">عرض</button></div></form><section class="grid" style="margin-bottom:18px"><div class="stat"><b>{{emps}}</b><span>الموظفون النشطون</span></div><div class="stat"><b>{{roles}}</b><span>المسميات الوظيفية</span></div><div class="stat"><b>{{count}}</b><span>التقييمات المسجلة خلال السنة</span></div><div class="stat"><b>{{avg if avg is not none else '—'}}{{'%' if avg is not none else ''}}</b><span>متوسط التقييمات المسجلة</span></div></section><div class="card"><h2>تطور التقييم الشهري — {{year}}</h2><div class="chart">{% for m,v in chart %}<div class="barcol"><small>{{v if v is not none else '—'}}</small><div class="bar" style="height:{{v if v is not none else 1}}%"></div><small>{{m}}</small></div>{% endfor %}</div><p class="muted">المتوسط لكل شهر يعتمد فقط على التقييمات المسجلة؛ لا تدخل الشهور غير المقيمة في الحساب.</p></div><div class="card"><div class="actions" style="justify-content:space-between"><h2>أحدث التقييمات</h2><a class="btn" href="{{url_for('evaluation')}}">+ تسجيل تقييم</a></div><div class="tablewrap"><table><thead><tr><th>الموظف</th><th>الشهر</th><th>النتيجة</th><th>التقدير</th><th></th></tr></thead><tbody>{% for e,v in recent %}<tr><td>{{e.name}}</td><td>{{e.month}}/{{e.year}}</td><td>{{v}}%</td><td>{{rating_label(v)}}</td><td><a href="{{url_for('evaluation',employee=e.employee_id,year=e.year,month=e.month)}}">عرض / تعديل</a></td></tr>{% else %}<tr><td colspan="5">لا توجد تقييمات بعد.</td></tr>{% endfor %}</tbody></table></div></div>''',year=year,emps=emps,roles=roles,count=len(entries),avg=overall,chart=chart,recent=recent,rating_label=rating_label)


@app.route('/')
def main_sections():
    return page('نظام SMART لإدارة الفرع','''{% if 'requests_view' in user_perms and pending_staff_count is defined and pending_staff_count() %}<div class="alert">عدد طلبات الموظفين بانتظار قرارك: {{pending_staff_count()}}. <a href="{{url_for('staff_requests.manager')}}">فتح طلبات الموظفين للاعتماد</a></div>{% endif %}{% if not nav_sections %}<div class="card"><p>لا توجد أقسام مفعّلة لحسابك. تواصل مع المدير لتفعيل الصلاحيات.</p></div>{% endif %}<div class="grid">{% for s in nav_sections %}<div class="card"><h2>{{s.title}}</h2><p>{{s.desc}}</p><a class="btn" href="{{s.url}}">{{s.button}}</a>{% for perm,txt,href in s.extra %}{% if perm in user_perms %} <a class="btn secondary" href="{{href}}">{{txt}}</a>{% endif %}{% endfor %}</div>{% endfor %}</div>''')

@app.route('/evaluation-section')
def evaluation_home():
    return page('قسم تقييم الموظفين','''<div class="card"><h2>إدارة التقييمات ومؤشرات الأداء</h2><p>قسم مستقل عن الخزينة، ويحافظ على بيانات الموظفين ودرجاتهم.</p><div class="actions"><a class="btn secondary" href="{{url_for('dashboard')}}">لوحة تقييم الموظفين</a><a class="btn" href="{{url_for('evaluation')}}">التقييم الشهري</a><a class="btn secondary" href="{{url_for('employees')}}">الموظفون</a><a class="btn secondary" href="{{url_for('criteria')}}">المعايير والأوزان</a><a class="btn secondary" href="{{url_for('reports')}}">التقارير السنوية</a><a class="btn secondary" href="{{url_for('legacy_report')}}">التقييمات المستوردة</a><a class="btn secondary" href="{{url_for('goals')}}">الأهداف KPI</a><a class="btn secondary" href="{{url_for('settings')}}">الإعدادات</a></div></div>''')

@app.route('/evaluation',methods=['GET','POST'])
def evaluation():
    now=datetime.now()
    with conn() as c:
        emps=c.execute('SELECT e.*,r.name role FROM employees e JOIN roles r ON r.id=e.role_id ORDER BY e.active DESC,e.name').fetchall()
        emp=int(request.values.get('employee') or (emps[0]['id'] if emps else 0));year=int(request.values.get('year') or now.year);month=int(request.values.get('month') or now.month)
        if not 1<=month<=12 or not 2020<=year<=2100:abort(400)
        try:
            validate_evaluation_period(year, month)
        except ValidationError:
            abort(400)
        employee=c.execute('SELECT e.*,r.name role FROM employees e JOIN roles r ON r.id=e.role_id WHERE e.id=?',(emp,)).fetchone()
        if not employee:abort(404)
        old=c.execute('SELECT * FROM evaluations WHERE employee_id=? AND year=? AND month=?',(emp,year,month)).fetchone()
        existing={s['criterion_id']:s for s in c.execute('SELECT * FROM scores WHERE evaluation_id=?',(old['id'],)).fetchall()} if old else {}
        criteria_rows=c.execute('SELECT * FROM criteria WHERE role_id=? AND (active=1 OR id IN (SELECT criterion_id FROM scores WHERE evaluation_id=?)) ORDER BY category,title',(employee['role_id'],old['id'] if old else -1)).fetchall()
        # Display criteria in original insertion order within category.
        criteria_rows=sorted(criteria_rows,key=lambda x:(0 if x['category']=='وظيفية' else 1,x['id']))
        if request.method=='POST':
            _check_csrf()
            if not criteria_rows:abort(400)
            data=[]
            for cr in criteria_rows:
                raw=request.form.get('rating_'+str(cr['id']))
                if not raw or not raw.isdigit() or int(raw) not in range(1,6):abort(400,'كل بند يتطلب درجة من 1 إلى 5')
                # Historical snapshot: editing existing month preserves its original weight and title.
                prior=existing.get(cr['id']);w=prior['weight'] if prior else cr['weight'];title=prior['title'] if prior else cr['title']
                data.append((cr['id'],cr['category'],title,w,int(raw),request.form.get('note_'+str(cr['id']),'').strip()))
            note=request.form.get('overall_note','').strip()
            if old:
                eid=old['id'];c.execute('UPDATE evaluations SET overall_note=?,updated_at=? WHERE id=?',(note,datetime.now().isoformat(timespec='seconds'),eid));c.execute('DELETE FROM scores WHERE evaluation_id=?',(eid,))
            else:
                eid=c.execute('INSERT INTO evaluations(employee_id,year,month,overall_note,updated_at) VALUES(?,?,?,?,?)',(emp,year,month,note,datetime.now().isoformat(timespec='seconds'))).lastrowid
            c.executemany('INSERT INTO scores(evaluation_id,criterion_id,category,title,weight,rating,note) VALUES(?,?,?,?,?,?,?)',[(eid,*r) for r in data]);c.commit()
            flash('تم حفظ تقييم الشهر بنجاح.')
            return redirect(url_for('evaluation',employee=emp,year=year,month=month))
        score=percent(list(existing.values()),weights(c)) if existing else None
        sums={cat:round(sum((existing[cr['id']]['weight'] if cr['id'] in existing else cr['weight']) for cr in criteria_rows if cr['category']==cat),2) for cat in ('وظيفية','شخصية')}
        return page('التقييم الشهري','''<div class="card noprint"><form class="fields" method="get"><div><label>الموظف</label><select name="employee">{% for e in emps %}<option value="{{e.id}}" {{'selected' if e.id==emp else ''}}>{{e.name}} — {{e.role}}</option>{% endfor %}</select></div><div><label>السنة</label><input name="year" type="number" value="{{year}}" min="2020" max="2100" required></div><div><label>الشهر</label><select name="month">{% for m in range(1,13) %}<option value="{{m}}" {{'selected' if m==month else ''}}>{{m}}</option>{% endfor %}</select></div><div><button class="btn">فتح النموذج</button></div></form></div><div class="card"><div class="actions" style="justify-content:space-between"><div><h2>{{employee.name}}</h2><p class="muted">{{employee.role}} • {{employee.branch}} • {{month}}/{{year}}</p></div><div>{% if score and score[1] is not none %}<div class="score">{{score[1]}}%</div><div class="pill">{{rating_label(score[1])}}</div>{% else %}<span class="pill">لم يُقيّم بعد</span>{% endif %}</div></div>{% for cat,total in sums.items() %}{% if total != 100 %}<div class="alert">ملاحظة: مجموع أوزان المعايير {{cat}} = {{total}}% بدلًا من 100%. يتم حساب المتوسط المرجح بقسمة مجموع (الدرجة × الوزن) على مجموع الأوزان الفعلية.</div>{% endif %}{% endfor %}<form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><input type="hidden" name="employee" value="{{emp}}"><input type="hidden" name="year" value="{{year}}"><input type="hidden" name="month" value="{{month}}">{% for cat in ['وظيفية','شخصية'] %}<div class="groupheader"><strong>المهارات {{cat}}</strong> <span class="muted"> — مجموع الأوزان {{sums[cat]}}%</span></div>{% for cr in criteria_rows if cr.category==cat %}<div class="criterion"><div><h3>{{cr.title}}</h3><p>{{cr.description}}</p></div><div><label>الوزن</label><span class="pill">{{existing[cr.id].weight if cr.id in existing else cr.weight}}%</span></div><div><label>الدرجة من 5</label><select name="rating_{{cr.id}}" required><option value="">اختر</option>{% for x in range(1,6) %}<option value="{{x}}" {{'selected' if cr.id in existing and existing[cr.id].rating==x else ''}}>{{x}} — {{['ضعيف','مقبول','جيد','جيد جدًا','ممتاز'][x-1]}}</option>{% endfor %}</select></div><div class="note"><label>ملاحظات هذا البند</label><textarea name="note_{{cr.id}}" placeholder="الأداء، أمثلة، نقاط للتحسين...">{{existing[cr.id].note if cr.id in existing else ''}}</textarea></div></div>{% endfor %}{% endfor %}<div style="margin:20px 0"><label>الملاحظات العامة وخطة التطوير</label><textarea name="overall_note" rows="3">{{old.overall_note if old else ''}}</textarea></div><div class="actions noprint"><button class="btn" type="submit">حفظ تقييم الشهر</button><button type="button" class="btn secondary" onclick="window.print()">طباعة النموذج</button><a class="btn secondary" href="{{url_for('reports',employee=emp,year=year)}}">المتوسط السنوي</a></div></form></div>''',emps=emps,emp=emp,year=year,month=month,employee=employee,criteria_rows=criteria_rows,existing=existing,old=old,score=score,sums=sums,rating_label=rating_label)

@app.route('/employees',methods=['GET','POST'])
def employees():
    with conn() as c:
        if request.method=='POST':
            _check_csrf()
            name=request.form.get('name','').strip();rid=int(request.form.get('role_id') or 0);branch=request.form.get('branch','').strip()
            if not name or not c.execute('SELECT 1 FROM roles WHERE id=?',(rid,)).fetchone():abort(400)
            c.execute('INSERT INTO employees(name,role_id,branch) VALUES(?,?,?)',(name,rid,branch));c.commit();flash('تمت إضافة الموظف.');return redirect(url_for('employees'))
        roles=c.execute('SELECT * FROM roles ORDER BY name').fetchall()
        data=c.execute('SELECT e.*,r.name role FROM employees e JOIN roles r ON r.id=e.role_id ORDER BY e.name').fetchall()
    return page('الموظفون','''<div class="card"><h2>إضافة موظف</h2><form method="post" class="fields"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><div><label>اسم الموظف</label><input name="name" required></div><div><label>المسمى الوظيفي</label><select name="role_id">{% for r in roles %}<option value="{{r.id}}">{{r.name}}</option>{% endfor %}</select></div><div><label>الفرع</label><input name="branch" value="الأقصر"></div><div><button class="btn">إضافة موظف</button></div></form></div><div class="card tablewrap"><table><thead><tr><th>الاسم</th><th>الوظيفة</th><th>الفرع</th><th>الحالة</th><th></th></tr></thead><tbody>{% for e in data %}<tr><td>{{e.name}}</td><td>{{e.role}}</td><td>{{e.branch}}</td><td>{{'نشط' if e.active else 'موقوف'}}</td><td><a href="{{url_for('evaluation',employee=e.id)}}">تقييم</a> • <a href="{{url_for('edit_employee',eid=e.id)}}">تعديل</a></td></tr>{% endfor %}</tbody></table></div>''',roles=roles,data=data)

@app.route('/employees/<int:eid>/edit',methods=['GET','POST'])
def edit_employee(eid):
    with conn() as c:
        e=c.execute('SELECT * FROM employees WHERE id=?',(eid,)).fetchone()
        if not e:abort(404)
        roles=c.execute('SELECT * FROM roles').fetchall()
        if request.method=='POST':
            _check_csrf()
            c.execute('UPDATE employees SET name=?,role_id=?,branch=?,active=? WHERE id=?',(request.form['name'].strip(),int(request.form['role_id']),request.form.get('branch','').strip(),1 if request.form.get('active') else 0,eid));c.commit();flash('تم تعديل الموظف.');return redirect(url_for('employees'))
    return page('تعديل بيانات الموظف','''<div class="card"><form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><div class="fields"><div><label>الاسم</label><input name="name" value="{{e.name}}" required></div><div><label>الوظيفة</label><select name="role_id">{% for r in roles %}<option value="{{r.id}}" {{'selected' if r.id==e.role_id else ''}}>{{r.name}}</option>{% endfor %}</select></div><div><label>الفرع</label><input name="branch" value="{{e.branch}}"></div><div><label>نشط</label><input type="checkbox" name="active" style="width:20px" {{'checked' if e.active else ''}}></div></div><button class="btn">حفظ التعديل</button></form></div>''',e=e,roles=roles)

@app.route('/criteria',methods=['GET','POST'])
def criteria():
    with conn() as c:
        roles=c.execute('SELECT * FROM roles ORDER BY name').fetchall()
        rid=int(request.values.get('role_id') or roles[0]['id']);role=c.execute('SELECT * FROM roles WHERE id=?',(rid,)).fetchone()
        if not role:abort(404)
        if request.method=='POST':
            _check_csrf()
            action=request.form.get('action')
            if action=='add':
                title=request.form.get('title','').strip();cat=request.form.get('category');w=float(request.form.get('weight') or 0)
                if not title or cat not in ('وظيفية','شخصية') or not 0<=w<=100:abort(400)
                c.execute('INSERT INTO criteria(role_id,category,title,description,weight) VALUES(?,?,?,?,?)',(rid,cat,title,request.form.get('description','').strip(),w))
            elif action=='update':
                for item in c.execute('SELECT id FROM criteria WHERE role_id=?',(rid,)).fetchall():
                    i=item['id'];wt=float(request.form.get('weight_'+str(i)) or 0)
                    if not 0<=wt<=100:abort(400)
                    c.execute('UPDATE criteria SET weight=?,active=? WHERE id=? AND role_id=?',(wt,1 if request.form.get('active_'+str(i)) else 0,i,rid))
            else:abort(400)
            c.commit();flash('تم حفظ المعايير والأوزان. لا تتغير أوزان التقييمات الشهرية المحفوظة سابقًا.');return redirect(url_for('criteria',role_id=rid))
        data=c.execute('SELECT * FROM criteria WHERE role_id=? ORDER BY CASE category WHEN "وظيفية" THEN 0 ELSE 1 END,id',(rid,)).fetchall()
        sums={cat:round(sum(x['weight'] for x in data if x['category']==cat and x['active']),2) for cat in ('وظيفية','شخصية')}
    return page('إدارة معايير التقييم','''<div class="card"><form method="get" class="fields"><div><label>اختر المسمى الوظيفي</label><select name="role_id">{% for r in roles %}<option value="{{r.id}}" {{'selected' if rid==r.id else ''}}>{{r.name}}</option>{% endfor %}</select></div><div><button class="btn">عرض المعايير</button></div></form><p class="muted">الوزن داخل كل فئة مستهدفه 100%. يمكن إضافة معايير أو إيقاف بنود لم تعد مستخدمة.</p><div class="actions"><span class="pill">وظيفية: {{sums['وظيفية']}}%</span><span class="pill">شخصية: {{sums['شخصية']}}%</span></div></div><div class="card"><h2>المعايير الحالية — {{role.name}}</h2><form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><input type="hidden" name="role_id" value="{{rid}}"><input type="hidden" name="action" value="update"><div class="tablewrap"><table><thead><tr><th>المعيار</th><th>الفئة</th><th>الوزن %</th><th>مفعّل</th></tr></thead><tbody>{% for c in data %}<tr><td><strong>{{c.title}}</strong><div class="muted" style="white-space:pre-wrap;max-width:580px">{{c.description}}</div></td><td>{{c.category}}</td><td><input class="smallinput" type="number" step="0.01" min="0" max="100" name="weight_{{c.id}}" value="{{c.weight}}"></td><td><input style="width:18px" type="checkbox" name="active_{{c.id}}" {{'checked' if c.active else ''}}></td></tr>{% endfor %}</tbody></table></div><button class="btn">حفظ الأوزان والتفعيل</button></form></div><div class="card"><h2>إضافة معيار جديد إلى {{role.name}}</h2><form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><input type="hidden" name="role_id" value="{{rid}}"><input type="hidden" name="action" value="add"><div class="fields"><div><label>عنوان المعيار</label><input name="title" required></div><div><label>الفئة</label><select name="category"><option>وظيفية</option><option>شخصية</option></select></div><div><label>الوزن %</label><input type="number" step="0.01" min="0" max="100" name="weight" value="0" required></div><div><button class="btn">إضافة المعيار</button></div></div><label>الوصف والأمثلة الداعمة</label><textarea name="description"></textarea></form></div>''',roles=roles,rid=rid,role=role,data=data,sums=sums)

@app.route('/settings',methods=['GET','POST'])
def settings():
    with conn() as c:
        if request.method=='POST':
            _check_csrf()
            a=float(request.form.get('functional_weight',-1));b=float(request.form.get('personal_weight',-1))
            try:
                validate_category_weights(a,b)
            except ValidationError as exc:
                flash(exc.message);return redirect(url_for('settings'))
            SQLiteEvaluationRepo(c).set_weights(a,b)
            c.commit();flash('تم تحديث الأوزان العامة. تتغير النتائج المعروضة بأثر رجعي عند تعديل وزن الفئتين.');return redirect(url_for('settings'))
        a,b=weights(c)
    return page('إعدادات الحساب','''<div class="card"><h2>أوزان أقسام التقييم</h2><p>كل فئة لها معايير مستقلة مجموع أوزانها المستهدف 100%. بعد حساب نتيجة المهارات الوظيفية والشخصية، تُدمج النتيجتان حسب هذه الأوزان العامة.</p><form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><div class="fields"><div><label>المهارات الوظيفية %</label><input name="functional_weight" type="number" step="0.01" min="0" max="100" value="{{a}}" required></div><div><label>المهارات الشخصية %</label><input name="personal_weight" type="number" step="0.01" min="0" max="100" value="{{b}}" required></div><div><button class="btn">حفظ الإعدادات</button></div></div></form><p class="muted">النظام يبدأ بوزن 50% وظيفي و50% شخصي كافتراض تنظيمي قابل للتعديل، لأن الملفات المرفقة تحدد أوزان البنود داخل كل فئة ولا تحدد وزن الجمع بين الفئتين.</p></div><div class="card"><h2>النسخ الاحتياطي</h2><p>تُخزن جميع البيانات في ملف <code>smart.db</code> داخل مجلد البرنامج. انسخ هذا الملف دوريًا بعد إغلاق البرنامج للاحتفاظ ببياناتك.</p></div>''',a=a,b=b)

@app.route('/reports')
def reports():
    year=int(request.args.get('year') or datetime.now().year);selected=int(request.args.get('employee') or 0)
    with conn() as c:
        emps=c.execute('SELECT e.id,e.name,r.name role FROM employees e JOIN roles r ON r.id=e.role_id ORDER BY e.name').fetchall()
        repo=SQLiteEvaluationRepo(c)
        evs=repo.list_evaluations_for_year(year,selected)
        scores_map=repo.scores_by_evaluation_ids([int(e['id']) for e in evs])
        w=repo.get_weights();lookup={(e['employee_id'],e['month']):percent(scores_map.get(int(e['id']),[]),w) for e in evs}
        rows=[]
        for e in emps:
            if selected and e['id']!=selected:continue
            nums=[lookup[(e['id'],m)][1] for m in range(1,13) if (e['id'],m) in lookup and lookup[(e['id'],m)][1] is not None]
            rows.append({'employee':e,'months':[(lookup[(e['id'],m)][1] if (e['id'],m) in lookup else None) for m in range(1,13)],'average':round(sum(nums)/len(nums),2) if nums else None,'count':len(nums)})
    return page('تقارير الأداء السنوية','''<div class="card noprint"><form method="get" class="fields"><div><label>السنة</label><input type="number" name="year" value="{{year}}" min="2020" max="2100"></div><div><label>الموظف</label><select name="employee"><option value="0">جميع الموظفين</option>{% for e in emps %}<option value="{{e.id}}" {{'selected' if selected==e.id else ''}}>{{e.name}}</option>{% endfor %}</select></div><div><button class="btn">عرض التقرير</button></div><div class="actions"><a class="btn secondary" href="{{url_for('export_csv',year=year,employee=selected)}}">تصدير CSV</a><button type="button" class="btn secondary" onclick="window.print()">طباعة</button></div></form></div><div class="card"><h2>نتائج الشهور — {{year}}</h2><p class="muted">المتوسط السنوي هو متوسط الشهور المسجلة فقط. الشهر الفارغ لا يحتسب صفرًا. يمكن الرجوع لكل شهر وتعديله دون تغيير الشهور الأخرى.</p><div class="tablewrap"><table><thead><tr><th>الموظف</th>{% for m in range(1,13) %}<th>{{m}}</th>{% endfor %}<th>المتوسط</th><th>عدد الشهور</th><th>التقدير</th></tr></thead><tbody>{% for r in rows %}<tr><td class="nowrap"><strong>{{r.employee.name}}</strong><div class="muted">{{r.employee.role}}</div></td>{% for v in r.months %}<td>{{v if v is not none else '—'}}</td>{% endfor %}<td><strong>{{r.average if r.average is not none else '—'}}{{'%' if r.average is not none else ''}}</strong></td><td>{{r.count}}</td><td>{{rating_label(r.average)}}</td></tr>{% endfor %}</tbody></table></div></div>''',year=year,selected=selected,emps=emps,rows=rows,rating_label=rating_label)

@app.route('/export.csv')
def export_csv():
    year=int(request.args.get('year') or datetime.now().year);selected=int(request.args.get('employee') or 0)
    out=io.StringIO();wr=csv.writer(out);wr.writerow(['الموظف','الوظيفة','السنة','الشهر','الوظيفية %','الشخصية %','الإجمالي %','التقدير','ملاحظات عامة','البند','درجة البند','وزن البند %','ملاحظات البند'])
    with conn() as c:
        repo=SQLiteEvaluationRepo(c)
        es=c.execute('SELECT v.*,e.name employee,r.name role FROM evaluations v JOIN employees e ON v.employee_id=e.id JOIN roles r ON e.role_id=r.id WHERE v.year=?'+(' AND v.employee_id=?' if selected else '')+' ORDER BY e.name,v.month',(year,selected) if selected else (year,)).fetchall()
        scores_map=repo.scores_by_evaluation_ids([int(e['id']) for e in es])
        w=repo.get_weights()
        for e in es:
            ss=scores_map.get(int(e['id']),[]);gr,overall=percent(ss,w)
            for s in ss:wr.writerow([e['employee'],e['role'],year,e['month'],gr['وظيفية'],gr['شخصية'],overall,rating_label(overall),e['overall_note'],s['title'],s['rating'],s['weight'],s['note']])
    return Response('\ufeff'+out.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename=smart_evaluations_{year}.csv'})


@app.route('/smart-logo.png')
def logo_file():
    return send_from_directory(BASE,'smart-logo.png',mimetype='image/png')

@app.route('/legacy')
def legacy_report():
    selected=int(request.args.get('employee') or 0)
    with conn() as c:
        emps=c.execute('SELECT id,name FROM employees ORDER BY name').fetchall()
        reviews=c.execute('SELECT v.*,e.name employee,r.name role FROM legacy_reviews v JOIN employees e ON e.id=v.employee_id JOIN roles r ON r.id=e.role_id WHERE (?=0 OR e.id=?) ORDER BY e.name,v.half,v.category',(selected,selected)).fetchall()
        groups=[]
        for v in reviews:
            items=c.execute('SELECT * FROM legacy_items WHERE review_id=? ORDER BY id',(v['id'],)).fetchall()
            value=compute_legacy_review_score(items)
            groups.append({'review':v,'items':items,'value':value})
    return page('التقييمات التاريخية المستوردة','''<div class="card"><p>هذه الدرجات مستوردة حرفيًا من نماذج SMART الأصلية عن النصف الأول والنصف الثاني لعام 2026؛ لا تُعتبر تقييمًا شهريًا، ولا تدخل في متوسطات الأشهر الجديدة. البنود ذات الوزن الصفري أو الدرجة صفر معروضة ولكنها مستبعدة من الحساب.</p><form class="fields" method="get"><div><label>الموظف</label><select name="employee"><option value="0">الجميع</option>{% for e in emps %}<option value="{{e.id}}" {{'selected' if selected==e.id else ''}}>{{e.name}}</option>{% endfor %}</select></div><div><button class="btn">عرض السجل</button></div></form></div>{% for g in groups %}<details class="card"><summary><strong>{{g.review.employee}}</strong> — {{g.review.category}} — النصف {{'الأول' if g.review.half==1 else 'الثاني'}} / {{g.review.year}} | <strong>{{g.value if g.value is not none else 'غير متاح'}}%</strong></summary><p class="muted">{{g.review.role}} · تاريخ النموذج: {{g.review.date_text}} · الملف: {{g.review.source_file}}</p><div class="tablewrap"><table><tr><th>المعيار</th><th>الوزن</th><th>الدرجة الأصلية</th><th>حالة الحساب</th></tr>{% for i in g['items'] %}<tr><td>{{i.title}}</td><td>{{i.weight}}%</td><td>{{i.rating}}</td><td>{{'محتسب' if i.included else 'مستبعد / غير منطبق'}}</td></tr>{% endfor %}</table></div></details>{% endfor %}''',groups=groups,emps=emps,selected=selected)

@app.route('/goals',methods=['GET','POST'])
def goals():
    now=datetime.now()
    with conn() as c:
        emps=c.execute('SELECT e.id,e.name,r.name role FROM employees e JOIN roles r ON r.id=e.role_id ORDER BY e.name').fetchall()
        emp=int(request.values.get('employee') or emps[0]['id']);year=int(request.values.get('year') or now.year);month=int(request.values.get('month') or now.month)
        if not 2020<=year<=2100 or not 1<=month<=12 or not c.execute('SELECT 1 FROM employees WHERE id=?',(emp,)).fetchone():abort(400)
        if request.method=='POST':
            _check_csrf()
            action=request.form.get('action')
            if action=='add':
                title=request.form.get('title','').strip();direction=request.form.get('direction','up')
                try: target=float(request.form.get('target',''));weight=float(request.form.get('weight','1'))
                except ValueError:abort(400)
                if not title or direction not in ('up','down') or target<=0 or weight<=0:abort(400)
                c.execute('INSERT INTO performance_goals(employee_id,title,description,unit,direction,target,weight) VALUES(?,?,?,?,?,?,?)',(emp,title,request.form.get('description','').strip(),request.form.get('unit','عدد').strip() or 'عدد',direction,target,weight))
            elif action=='save':
                for g in c.execute('SELECT * FROM performance_goals WHERE employee_id=? AND active=1',(emp,)).fetchall():
                    raw=request.form.get('actual_'+str(g['id']),'').strip()
                    if not raw:
                        c.execute('DELETE FROM goal_values WHERE goal_id=? AND year=? AND month=?',(g['id'],year,month));continue
                    try: actual=float(raw)
                    except ValueError:abort(400)
                    if actual<0:abort(400)
                    c.execute('INSERT INTO goal_values(goal_id,year,month,actual,note) VALUES(?,?,?,?,?) ON CONFLICT(goal_id,year,month) DO UPDATE SET actual=excluded.actual,note=excluded.note',(g['id'],year,month,actual,request.form.get('note_'+str(g['id']),'').strip()))
            elif action=='disable':
                gid=int(request.form.get('goal_id') or 0)
                c.execute('UPDATE performance_goals SET active=0 WHERE id=? AND employee_id=?',(gid,emp))
            else:abort(400)
            c.commit();flash('تم حفظ مؤشرات الأداء.');return redirect(url_for('goals',employee=emp,year=year,month=month))
        raw=c.execute('SELECT g.*,v.actual,v.note FROM performance_goals g LEFT JOIN goal_values v ON v.goal_id=g.id AND v.year=? AND v.month=? WHERE g.employee_id=? AND g.active=1 ORDER BY g.id',(year,month,emp)).fetchall()
        entries=[]
        for g in raw:
            entries.append({'data':g,'result':compute_kpi_result(g['actual'],g['target'],g['direction'])})
        avg=compute_kpi_average(entries)
    return page('مؤشرات الأداء القابلة للقياس KPI','''<div class="card"><p>أهداف SMART: محددة وقابلة للقياس ومرتبطة بالدور الوظيفي ولها هدف رقمي وفترة زمنية. أدخل القيمة المستهدفة والقيمة الفعلية؛ للنشاط الذي يفضل أن يقل مثل الأخطاء استخدم «الأقل أفضل». النتيجة القصوى لكل مؤشر 120%، والمتوسط يعتمد فقط على المؤشرات التي تم إدخال نتائجها. هذه المؤشرات <strong>مستقلة</strong> عن التقييم الأساسي لتجنب تغيير معايير الموارد البشرية دون قرار إداري.</p><form class="fields" method="get"><div><label>الموظف</label><select name="employee">{% for e in emps %}<option value="{{e.id}}" {{'selected' if emp==e.id else ''}}>{{e.name}} — {{e.role}}</option>{% endfor %}</select></div><div><label>السنة</label><input name="year" type="number" value="{{year}}"></div><div><label>الشهر</label><select name="month">{% for m in range(1,13) %}<option value="{{m}}" {{'selected' if m==month else ''}}>{{m}}</option>{% endfor %}</select></div><div><button class="btn">عرض</button></div></form></div><div class="card"><h2>نتيجة مؤشرات الشهر: {{avg if avg is not none else 'لم تُسجل بعد'}}{{'%' if avg is not none else ''}}</h2><form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><input type="hidden" name="employee" value="{{emp}}"><input type="hidden" name="month" value="{{month}}"><input type="hidden" name="year" value="{{year}}"><input type="hidden" name="action" value="save"><div class="tablewrap"><table><tr><th>المؤشر</th><th>المستهدف</th><th>الفعلي</th><th>الإنجاز</th><th>ملاحظات وأدلة</th></tr>{% for item in entries %}{% set g=item.data %}<tr><td><strong>{{g.title}}</strong><div class="muted">{{g.description}}</div></td><td>{{g.target}} {{g.unit}}<div class="muted">{{'الأعلى أفضل' if g.direction=='up' else 'الأقل أفضل'}} · وزن {{g.weight}}</div></td><td><input type="number" name="actual_{{g.id}}" step="any" min="0" value="{{g.actual if g.actual is not none else ''}}" placeholder="لم يُقَس"></td><td>{{item.result if item.result is not none else '—'}}{{'%' if item.result is not none else ''}}</td><td><textarea name="note_{{g.id}}">{{g.note or ''}}</textarea></td></tr>{% endfor %}</table></div><button class="btn">حفظ النتائج</button></form></div><div class="card"><h2>إضافة مؤشر أداء خاص بالموظف</h2><form method="post"><input type="hidden" name="csrf_token" value="{{csrf_token}}"><input type="hidden" name="action" value="add"><input type="hidden" name="employee" value="{{emp}}"><input type="hidden" name="year" value="{{year}}"><input type="hidden" name="month" value="{{month}}"><div class="fields"><div><label>اسم المؤشر</label><input name="title" required placeholder="مثال: طلبات الدعم المغلقة في الموعد"></div><div><label>الهدف الشهري</label><input type="number" step="any" min="0.0001" name="target" required></div><div><label>وحدة القياس</label><input name="unit" value="عدد"></div><div><label>اتجاه الأداء</label><select name="direction"><option value="up">الأعلى أفضل</option><option value="down">الأقل أفضل</option></select></div><div><label>الوزن النسبي</label><input type="number" name="weight" value="1" min="0.01" step="0.01"></div><div><label>التفاصيل ومصدر القياس</label><textarea name="description"></textarea></div></div><button class="btn">إضافة KPI</button></form></div><div class="card"><h2>أمثلة مناسبة للوظائف</h2><p class="muted">الدعم الفني: زمن حل الأعطال، ونسبة الالتزام بمستوى الخدمة SLA. خدمة العملاء: رضا العملاء CSAT، ونسبة حل الطلبات من أول اتصال FCR. الصيانة: معدل الأعطال المتكررة، ووقت الإصلاح MTTR. الرقابة والجودة: نسبة الالتزام بالإجراءات، وإغلاق الملاحظات. الإداري: دقة المستندات والالتزام بالمواعيد. الخدمات والسائقون: الالتزام بالسلامة، والانضباط، وجودة الخدمة. تُحدد الأهداف من واقع بيانات الشركة، ولا تُفرض قيم افتراضية غير معتمدة.</p></div>''',emps=emps,emp=emp,year=year,month=month,entries=entries,avg=avg)

from cash_routes import bp as cash_bp, setup as setup_cash
app.register_blueprint(cash_bp)
setup_cash(DB,BASE,page)

if __name__=='__main__':
    from unified_server import application
    from waitress import serve
    from unified_server import load_settings
    cfg=load_settings()
    serve(application,host=cfg['host'],port=cfg['port'],threads=8)
else:
    if not os.path.isfile(DB):
        raise RuntimeError("smart.db not found beside app.py; copy your verified merged database first")
    init()
