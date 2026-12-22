"""End-to-end check of the thin routes on a COPY of your real database (never the live file).

    set SMART_REAL_DB=C:\\path\\to\\smart.db        (any copy of smart.db)
    python -m unittest tests.integration_http -v

The test copies the database to a temporary folder together with the program files, starts the app inside the test
client, and walks through: start-up migrations, settlement pages, advance-request decision, and the cancel/change/approve flows.
"""
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL = os.environ.get('SMART_REAL_DB', '')


@unittest.skipUnless(REAL and os.path.exists(REAL), 'set SMART_REAL_DB to a copy of smart.db to run the HTTP integration test')
class HttpFlows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.app_dir = os.path.join(cls.tmp, 'app')
        shutil.copytree(ROOT, cls.app_dir, ignore=shutil.ignore_patterns('__pycache__', '*.db*', 'logs', 'tests'))
        shutil.copy(REAL, os.path.join(cls.app_dir, 'smart.db'))
        cls.db_path = os.path.join(cls.app_dir, 'smart.db')
        cls.before = sqlite3.connect(cls.db_path)
        cls.counts_before = {t: cls.before.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('cash_entries', 'staff_advances', 'staff_spending', 'advance_returns')}
        sys.path.insert(0, cls.app_dir)
        os.chdir(cls.app_dir)
        import unified_server as U
        from werkzeug.security import generate_password_hash
        from werkzeug.test import Client

        class Buffered(Client):
            def open(self, *a, **k):
                k.setdefault('buffered', True)
                return super().open(*a, **k)
        cls.U = U
        with U.auth_db() as c:
            c.execute('INSERT OR REPLACE INTO app_users VALUES(?,?,?)', ('manager', 'manager', generate_password_hash('ManagerPass123')))
            c.execute('INSERT OR REPLACE INTO app_users VALUES(?,?,?)', ('staff', 'staff', generate_password_hash('StaffPass12345')))
            c.commit()
        cls.m = Buffered(U.application)
        cls.m.post('/login', data={'username': 'manager', 'password': 'ManagerPass123'})
        cls.s = Buffered(U.application)
        cls.s.post('/login', data={'username': 'staff', 'password': 'StaffPass12345'})
        cls.db = sqlite3.connect(cls.db_path)
        cls.db.row_factory = sqlite3.Row
        cls.db.isolation_level = None

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls.before.close()
        os.chdir(ROOT)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def csrf(self):
        # the manager page only carries the token inside the forms of pending requests: make sure one exists
        emp = self.db.execute('SELECT id FROM employees WHERE active=1 LIMIT 1').fetchone()[0]
        self.request(employee_id=emp, kind='advance', amount_cents=100, purpose='token')
        html = self.m.get('/staff-cash/manager').get_data(as_text=True)
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def request(self, **cols):
        keys = ','.join(cols)
        return self.db.execute(f'INSERT INTO staff_cash_requests({keys}) VALUES({",".join("?" * len(cols))})', tuple(cols.values())).lastrowid

    # ------------------------------------------------------------------ start-up
    def test_01_migrations_applied_without_losing_data(self):
        versions = [r[0] for r in self.db.execute('SELECT version FROM schema_migrations')]
        import migrations
        self.assertEqual(len(versions), len(migrations.MIGRATIONS))
        for table, n in self.counts_before.items():
            self.assertGreaterEqual(self.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], n)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertIn('>=0', self.db.execute("SELECT sql FROM sqlite_master WHERE name='staff_advances'").fetchone()[0].replace(' ', ''))

    def test_02_settlement_pages_open(self):
        for url in ('/cash/settlements/', '/cash/settlements/current', '/cash/settlements/current.xlsx', '/m/treasury', '/reserve/', '/staff-cash/manager', '/staff-cash/manager/review-log'):
            self.assertEqual(self.m.get(url).status_code, 200, url)

    def test_02b_update_spending_date_route(self):
        sp = self.db.execute("SELECT id,spend_date FROM staff_spending ORDER BY id DESC LIMIT 1").fetchone()
        html = self.m.get('/cash/settlements/current').get_data(as_text=True)
        token = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        url = f'/cash/settlements/spending/{sp["id"]}/date'
        self.assertEqual(self.s.post(url, data={'csrf': token, 'spend_date': sp['spend_date']}).status_code, 403)
        self.assertEqual(self.m.post(url, data={'csrf': 'bad', 'spend_date': sp['spend_date']}).status_code, 400)
        self.assertEqual(self.m.post(url, data={'csrf': token, 'spend_date': sp['spend_date'], 'spend_ids': str(sp['id'] + 1000)}).status_code, 400)
        self.assertEqual(self.m.post(url, data={'csrf': token, 'spend_date': sp['spend_date'], 'spend_ids': str(sp['id'])}).status_code, 302)

    # ------------------------------------------------------------------ advance request decision
    def test_03_manager_page_with_pending_advance_request_and_decision(self):
        emp = self.db.execute('SELECT id FROM employees WHERE active=1 LIMIT 1').fetchone()[0]
        rid = self.request(employee_id=emp, kind='advance', amount_cents=12300, purpose='اختبار')
        self.assertEqual(self.m.get('/staff-cash/manager').status_code, 200)
        token = self.csrf()
        self.assertEqual(self.s.post(f'/staff-cash/manager/{rid}/decide', data={'csrf': token, 'decision': 'approved'}).status_code, 403)
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid}/decide', data={'csrf': 'bad', 'decision': 'approved'}).status_code, 400)
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid}/decide', data={'csrf': token, 'decision': 'later'}).status_code, 400)
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid}/decide', data={'csrf': token, 'decision': 'approved', 'manager_note': 'ok'}).status_code, 302)
        req = self.db.execute('SELECT * FROM staff_cash_requests WHERE id=?', (rid,)).fetchone()
        self.assertEqual(req['status'], 'approved')
        adv = self.db.execute('SELECT * FROM staff_advances WHERE id=?', (req['advance_id'],)).fetchone()
        self.assertEqual(adv['amount_cents'], 12300)
        self.assertEqual(self.db.execute('SELECT cash_out FROM cash_entries WHERE id=?', (adv['cash_entry_id'],)).fetchone()[0], 123.0)
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid}/decide', data={'csrf': token, 'decision': 'approved'}).status_code, 409)
        self.assertEqual(self.m.post('/staff-cash/manager/999999/decide', data={'csrf': token, 'decision': 'approved'}).status_code, 404)
        rid2 = self.request(employee_id=emp, kind='advance', amount_cents=500, purpose='x')
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid2}/decide', data={'csrf': token, 'decision': 'rejected'}).status_code, 302)
        self.assertEqual(self.db.execute('SELECT status FROM staff_cash_requests WHERE id=?', (rid2,)).fetchone()[0], 'rejected')

    # ------------------------------------------------------------------ review actions
    def review(self, target_type, target_id, action, note='سبب', **extra):
        emp = self.db.execute('SELECT id FROM employees WHERE active=1 LIMIT 1').fetchone()[0]
        col = 'cash_entry_id' if target_type == 'cash' else 'spending_id'
        rid = self.request(employee_id=emp, kind='review', note='مراجعة', target_type=target_type, target_id=target_id, **{col: target_id})
        data = {'csrf': self.csrf(), 'action': action, 'manager_note': note}
        data.update(extra)
        return rid, self.m.post(f'/staff-cash/manager/{rid}/review-action', data=data)

    def test_04_cancel_flows(self):
        entry = self.db.execute("SELECT id FROM cash_entries WHERE cash_out>0 AND is_cancelled=0 AND category<>'عهدة' ORDER BY id DESC LIMIT 1").fetchone()[0]
        rid, r = self.review('cash', entry, 'cancel')
        self.assertEqual(r.status_code, 302)
        row = self.db.execute('SELECT cash_out,is_cancelled FROM cash_entries WHERE id=?', (entry,)).fetchone()
        self.assertEqual((row[0], row[1]), (0.0, 1))
        self.assertEqual(self.db.execute('SELECT action FROM staff_cash_review_log WHERE request_id=?', (rid,)).fetchone()[0], 'cancel')
        # a custody hand-over (this used to crash with a CHECK constraint error)
        adv = self.db.execute('SELECT id,cash_entry_id FROM staff_advances WHERE amount_cents>0 AND cash_entry_id IS NOT NULL ORDER BY id DESC LIMIT 1').fetchone()
        rid, r = self.review('cash', adv['cash_entry_id'], 'cancel', note='عهدة بالخطأ')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.db.execute('SELECT amount_cents FROM staff_advances WHERE id=?', (adv['id'],)).fetchone()[0], 0)
        # employee spending
        sp = self.db.execute("SELECT id FROM staff_spending WHERE status<>'rejected' ORDER BY id DESC LIMIT 1").fetchone()[0]
        rid, r = self.review('spending', sp, 'cancel')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.db.execute('SELECT status FROM staff_spending WHERE id=?', (sp,)).fetchone()[0], 'rejected')
        # the settlement statement still opens and has consistent saved balances
        self.assertEqual(self.m.get('/cash/settlements/').status_code, 200)

    def test_05_error_mapping(self):
        token = self.csrf()
        entry = self.db.execute('SELECT id FROM cash_entries WHERE is_cancelled=1 LIMIT 1').fetchone()[0]
        rid, r = self.review('cash', entry, 'cancel')
        self.assertEqual(r.status_code, 302)                                    # "already cancelled" -> message + redirect
        self.assertEqual(self.db.execute('SELECT status FROM staff_cash_requests WHERE id=?', (rid,)).fetchone()[0], 'pending')   # failed rule -> nothing saved
        emp = self.db.execute('SELECT id FROM employees WHERE active=1 LIMIT 1').fetchone()[0]
        done = self.request(employee_id=emp, kind='review', note='x', target_type='cash', target_id=entry, cash_entry_id=entry, status='approved')
        self.assertEqual(self.m.post(f'/staff-cash/manager/{done}/review-action', data={'csrf': token, 'action': 'cancel', 'manager_note': 'x'}).status_code, 409)
        self.assertEqual(self.m.post('/staff-cash/manager/999999/review-action', data={'csrf': token, 'action': 'cancel', 'manager_note': 'x'}).status_code, 404)
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid}/review-action', data={'csrf': token, 'action': 'explode'}).status_code, 400)
        self.assertEqual(self.m.post(f'/staff-cash/manager/{rid}/review-action', data={'csrf': 'bad', 'action': 'cancel'}).status_code, 400)
        self.assertEqual(self.s.post(f'/staff-cash/manager/{rid}/review-action', data={'csrf': token, 'action': 'cancel'}).status_code, 403)
        rid3, r = self.review('cash', entry, 'cancel', note='')
        self.assertEqual(r.status_code, 302)                                    # empty reason is refused with a message
        self.assertEqual(self.db.execute('SELECT status FROM staff_cash_requests WHERE id=?', (rid3,)).fetchone()[0], 'pending')

    def test_06_change_and_approve(self):
        sp = self.db.execute("SELECT id,spend_date FROM staff_spending WHERE status='pending' ORDER BY id DESC LIMIT 1").fetchone()
        if sp:
            rid, r = self.review('spending', sp['id'], 'change', note='تصحيح', spend_date=sp['spend_date'], payee='محطة', category='بنزين', description='بنزين', invoice='F9', amount='10.50')
            self.assertEqual(r.status_code, 302)
            row = self.db.execute('SELECT status,amount_cents FROM staff_spending WHERE id=?', (sp['id'],)).fetchone()
            self.assertEqual((row[0], row[1]), ('approved', 1050))
        entry = self.db.execute('SELECT id FROM cash_entries WHERE is_cancelled=0 ORDER BY id DESC LIMIT 1').fetchone()[0]
        rid, r = self.review('cash', entry, 'approve', note='')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.db.execute('SELECT status FROM staff_cash_requests WHERE id=?', (rid,)).fetchone()[0], 'approved')

    def test_07_whole_program_smoke(self):
        for url in ('/', '/cash/', '/cash/settlements/', '/advances/', '/staff-cash/manager', '/reserve/', '/evaluation-section', '/employees',
                    '/mills-analytics/', '/mills-analytics/alerts', '/mills-analytics/cleanup', '/merchant-system/', '/m/', '/m/treasury', '/m/mills', '/m/ops',
                    '/manager/users', '/manager/server-settings'):
            self.assertIn(self.m.get(url).status_code, (200, 302), url)
        for url in ('/advances/', '/staff-cash/', '/mills-analytics/'):
            self.assertIn(self.s.get(url).status_code, (200, 302), url)
        self.assertEqual(self.s.get('/cash/settlements/').status_code, 200)            # staff may read the statement (staff_treasury)
        for url in ('/reserve/', '/manager/users', '/staff-cash/manager', '/cash/settlements/mark'):
            self.assertEqual(self.s.get(url).status_code, 403, url)


if __name__ == '__main__':
    unittest.main()
