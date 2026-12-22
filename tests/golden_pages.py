"""Golden-master check for the HTML pages: crawl every parameter-free GET page (plus a sample of detail pages) as manager, staff and
a custom account on a COPY of a database, normalise volatile values, and either save the result or compare it with a saved run.

    set SMART_REAL_DB=C:\\path\\to\\copy_of_smart.db
    python tests/golden_pages.py capture golden_before        (before a refactor)
    python tests/golden_pages.py compare golden_before        (after it: prints every page whose HTML changed)
"""
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOLATILE = [
    (re.compile(r'(name="csrf(?:_token)?"\s+value=")[^"]*(")'), r'\1X\2'),
    (re.compile(r'(csrf=)[A-Za-z0-9_\-]{16,}'), r'\1X'),
    (re.compile(r'آخر تحديث \d\d:\d\d'), 'آخر تحديث HH:MM'),
    (re.compile(r'20\d\d-\d\d-\d\d[ T]\d\d:\d\d:\d\d'), 'TS'),
]


def normalise(html):
    for rx, rep in VOLATILE:
        html = rx.sub(rep, html)
    return html


def main(mode, out_dir):
    real = os.environ.get('SMART_REAL_DB', '')
    if not (real and os.path.exists(real)):
        raise SystemExit('set SMART_REAL_DB to a copy of smart.db')
    tmp = tempfile.mkdtemp()
    app_dir = os.path.join(tmp, 'app')
    shutil.copytree(ROOT, app_dir, ignore=shutil.ignore_patterns('__pycache__', '*.db*', 'logs', 'tests', 'golden*'))
    shutil.copy(real, os.path.join(app_dir, 'smart.db'))
    sys.path.insert(0, app_dir)
    os.chdir(app_dir)
    import unified_server as U
    from werkzeug.security import generate_password_hash
    from werkzeug.test import Client

    class Buffered(Client):
        def open(self, *a, **k):
            k.setdefault('buffered', True)
            return super().open(*a, **k)
    db = sqlite3.connect(os.path.join(app_dir, 'smart.db'))
    db.row_factory = sqlite3.Row
    # deterministic extra data: one settlement, pending requests of both kinds, a custom account
    emp = db.execute('SELECT id FROM employees WHERE active=1 ORDER BY id LIMIT 1').fetchone()[0]
    if not db.execute('SELECT 1 FROM custody_settlements').fetchone():
        db.execute("INSERT INTO custody_settlements(settle_date,label_year,label_month,note,created_by,created_at) VALUES('2026-11-23',2026,11,'golden','manager','2026-12-01 00:00:00')")
    db.execute("INSERT INTO staff_cash_requests(employee_id,kind,amount_cents,purpose,created_at) VALUES(?,'advance',12345,'golden','2026-12-01 00:00:00')", (emp,))
    cash = db.execute('SELECT id FROM cash_entries WHERE cash_out>0 ORDER BY id DESC LIMIT 1').fetchone()[0]
    db.execute("INSERT INTO staff_cash_requests(employee_id,kind,cash_entry_id,note,target_type,target_id,created_at) VALUES(?,'review',?,'golden','cash',?,'2026-12-01 00:00:00')", (emp, cash, cash))
    db.commit()
    from services.settlement_service import refresh_snapshots
    refresh_snapshots(db)
    db.commit()
    with U.auth_db() as c:
        for u, role, pw in (('manager', 'manager', 'ManagerPass123'), ('staff', 'staff', 'StaffPass12345'), ('golden_user', 'mills_manager', 'GoldenPass12345')):
            c.execute('INSERT OR REPLACE INTO app_users VALUES(?,?,?)', (u, role, generate_password_hash(pw)))
        c.execute("INSERT OR REPLACE INTO user_permissions VALUES('golden_user','cash_view,allowances_view,reserve_view,evaluation_view,mills_view,merchants_view')")
        c.commit()
    sample = {'entry_id': cash, 'sid': db.execute('SELECT id FROM custody_settlements LIMIT 1').fetchone()[0]}
    sessions = {}
    for name, (user, pw) in {'manager': ('manager', 'ManagerPass123'), 'staff': ('staff', 'StaffPass12345'), 'custom': ('golden_user', 'GoldenPass12345')}.items():
        cl = Buffered(U.application)
        cl.post('/login', data={'username': user, 'password': pw})
        sessions[name] = cl
    urls = []
    for rule in U.app.url_map.iter_rules():
        if 'GET' not in rule.methods or rule.endpoint in ('static', 'logout'):
            continue
        path = rule.rule
        for arg in rule.arguments:
            value = sample.get(arg, 1)
            path = re.sub(r'<(?:[a-z]+:)?%s>' % arg, str(value), path)
        urls.append((rule.endpoint, path))
    urls += [('mobile', '/m/'), ('mobile', '/m/treasury'), ('mobile', '/m/mills?month=2026-12'), ('mobile', '/m/ops'),
             ('settlements', f"/cash/settlements/mark/{cash}"), ('cash', '/cash/ledger?year=2027&month=1')]
    result = {}
    for who, cl in sessions.items():
        for endpoint, path in sorted(set(urls)):
            if path.endswith(('.xlsx', '.csv', '.json')) or '/backup' in path or 'download' in path:
                continue
            try:
                r = cl.get(path)
            except Exception as exc:                                        # an unhandled error is part of the record
                result[f'{who} {path}'] = f'RAISED {type(exc).__name__}'
                continue
            ctype = r.headers.get('Content-Type', '')
            body = normalise(r.get_data(as_text=True)) if 'html' in ctype else f'[{ctype} {r.status_code}]'
            result[f'{who} {path}'] = f'{r.status_code}\n{body}'
    os.makedirs(out_dir, exist_ok=True) if mode == 'capture' else None
    changed = 0
    for key, body in sorted(result.items()):
        fname = os.path.join(out_dir, hashlib.md5(key.encode()).hexdigest() + '.txt')
        if mode == 'capture':
            with open(fname, 'w', encoding='utf8') as f:
                f.write(key + '\n' + body)
        else:
            old = open(fname, encoding='utf8').read().split('\n', 1)[1] if os.path.exists(fname) else None
            if old != body:
                changed += 1
                print('CHANGED', key)
                if os.environ.get('GOLDEN_DIFF') and old is not None:
                    import difflib
                    sm = difflib.SequenceMatcher(None, old, body, autojunk=False)
                    for tag, i1, i2, j1, j2 in [o for o in sm.get_opcodes() if o[0] != 'equal'][:4]:
                        print('   ', tag, repr(old[max(0, i1 - 50):i2 + 30]), '=>', repr(body[max(0, j1 - 50):j2 + 30]))
    print(('captured %d pages' % len(result)) if mode == 'capture' else f'compared {len(result)} pages, {changed} changed')
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not changed else 1


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] not in ('capture', 'compare'):
        raise SystemExit(__doc__)
    sys.exit(main(sys.argv[1], os.path.abspath(sys.argv[2])))
