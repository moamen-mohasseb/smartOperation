"""Unit tests for the service layer. Run:  python -m unittest discover -s tests -v   (no web server needed)."""
import json
import os
import sqlite3
import sys
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import migrations                                                         # noqa: E402
from services import Conflict, NotFound, ValidationError                  # noqa: E402
from services import cancellation_service as canc                         # noqa: E402
from services import custody_service as cust                              # noqa: E402
from services import settlement_service as sett                           # noqa: E402
from services.common import to_cents                                      # noqa: E402
from tests.fixtures import SCHEMA, connect, make_db                       # noqa: E402

TODAY = date(2026, 12, 10)


class Base(unittest.TestCase):
    def setUp(self):
        self.path, self.ids = make_db()
        self.conn = connect(self.path)
        self.addCleanup(lambda: (self.conn.close(), os.path.exists(self.path) and os.unlink(self.path)))

    def settle_nov(self):
        return sett.create_settlement(self.conn, day='2026-11-23', label_year=2026, label_month=11, note='t', created_by='tester', today=TODAY)

    def request(self, target_type, target_id, kind='review', status='pending'):
        col = 'cash_entry_id' if target_type == 'cash' else 'spending_id'
        return self.conn.execute(f"INSERT INTO staff_cash_requests(employee_id,kind,{col},note,target_type,target_id,status) VALUES(1,?,?,?,?,?,?)",
                                 (kind, target_id, 'طلب مراجعة', target_type, target_id, status)).lastrowid

    def closing(self, number):
        return next(p['closing'] for p in sett.build_chain(self.conn, TODAY) if p['number'] == number)


class MigrationTests(Base):
    def test_all_applied_once_and_idempotent(self):
        before = [r[0] for r in self.conn.execute('SELECT version FROM schema_migrations')]
        self.assertEqual(len(before), len(migrations.MIGRATIONS))
        result = migrations.run(self.path)
        self.assertEqual(result, {'applied': [], 'deferred': []})

    def test_zero_custody_now_allowed_and_data_kept(self):
        self.conn.execute('UPDATE staff_advances SET amount_cents=0 WHERE id=?', (self.ids['adv_nov'],))
        self.conn.execute('UPDATE advance_returns SET amount_cents=0 WHERE id=?', (self.ids['ret'],))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM staff_advances').fetchone()[0], 2)
        self.assertEqual(self.conn.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertTrue(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='ix_advances_employee'").fetchone())   # index recreated

    def test_empty_database_gets_the_complete_schema(self):
        """A brand-new database: the base schemas (007-013) run first, so nothing is left deferred."""
        fresh = self.path + '.empty'
        result = migrations.run(fresh)
        conn = connect(fresh)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        os.unlink(fresh)
        self.assertEqual(result['deferred'], [])
        self.assertEqual(len(result['applied']), len(migrations.MIGRATIONS))
        for needed in ('app_users', 'user_permissions', 'cash_entries', 'staff_advances', 'reserve_entries', 'mills_profile', 'mch_merchants',
                       'staff_cash_requests', 'custody_settlements', 'employees', 'schema_migrations'):
            self.assertIn(needed, tables)

    def test_dependent_step_is_deferred_when_its_table_is_missing(self):
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        self.assertEqual(migrations.m003_cash_cancellation_columns(conn), migrations.DEFER)
        self.assertEqual(migrations.m006_allow_zero_custody(conn), migrations.DEFER)

    def test_verify_reports_missing_tables(self):
        migrations.verify(self.path, ['cash_entries'])
        with self.assertRaises(RuntimeError):
            migrations.verify(self.path, ['no_such_table'])


class CustodyTests(Base):
    def test_one_formula_everywhere(self):
        # custody 300: spent 130 (80+50 approved) - returned 20 -> remaining 150
        remaining, spent, returned = cust.advance_summary(self.conn, self.ids['adv_nov'])
        self.assertEqual((remaining, spent, returned), (15000, 13000, 2000))
        # Dec custody 400: 60+40 pending counted as spent -> remaining 300
        self.assertEqual(cust.advance_summary(self.conn, self.ids['adv_dec'])[0], 30000)
        balance = cust.employee_balance(self.conn, 1)
        self.assertEqual(balance['remaining'], 45000)
        lines = cust.employee_balances(self.conn)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['remaining'], balance['remaining'])            # per-employee == grouped formula
        self.assertEqual((lines[0]['handed'], lines[0]['spent'], lines[0]['returned']), (70000, 23000, 2000))

    def test_rejected_spending_is_not_counted(self):
        self.conn.execute("UPDATE staff_spending SET status='rejected' WHERE id=?", (self.ids['sp1'],))
        self.assertEqual(cust.advance_summary(self.conn, self.ids['adv_nov'])[0], 23000)

    def test_end_date_limits_the_balance(self):
        lines = cust.employee_balances(self.conn, end='2026-11-23')
        self.assertEqual(lines[0]['handed'], 30000)
        self.assertEqual(lines[0]['remaining'], 30000 - 13000 - 2000)

    def test_same_person_registered_twice_is_one_line(self):
        self.conn.execute("INSERT INTO employees(id,name) VALUES(9,'أحمد ')")
        self.conn.execute("INSERT INTO staff_advances(employee_id,amount_cents,paid_date) VALUES(9,1000,'2026-11-11')")
        lines = cust.employee_balances(self.conn)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['handed'], 71000)


class SettlementTests(Base):
    def test_open_chain_before_any_settlement(self):
        chain = sett.build_chain(self.conn, TODAY)
        self.assertEqual(len(chain), 1)
        cur = chain[0]
        self.assertEqual((cur['opening'], cur['cash_in'], cur['cash_out']), (1000.0, 520.0, 1050.0))
        self.assertEqual(cur['closing'], 470.0)

    def test_settlement_saves_closing_and_carries_it_forward(self):
        sid = self.settle_nov()
        row = self.conn.execute('SELECT * FROM custody_settlements WHERE id=?', (sid,)).fetchone()
        self.assertEqual((row['opening'], row['cash_in'], row['manager_out'], row['custody_out'], row['closing']), (1000.0, 520.0, 300.0, 300.0, 920.0))
        chain = sett.build_chain(self.conn, TODAY)
        nov, dec = chain
        self.assertTrue(nov['closed'])
        self.assertEqual((dec['number'], dec['opening'], dec['cash_in'], dec['manager_out'], dec['custody_out'], dec['closing']), (12, 920.0, 0.0, 50.0, 400.0, 470.0))
        self.assertEqual(dec['actual_expenses'], 50.0 + 100.0)                 # manager 50 + employees 60+40 pending
        self.assertEqual(dec['staff_remaining'], 450.0)

    def test_split_expense_is_one_line_with_summed_amount(self):
        self.settle_nov()
        dec = sett.build_chain(self.conn, TODAY)[-1]
        groups = dec['staff']['spending_grouped']
        self.assertEqual(len(groups), 1)
        self.assertEqual((groups[0]['amount_cents'], groups[0]['parts']), (10000, [6000, 4000]))
        self.assertEqual(dec['staff']['totals']['pending'], 10000)               # totals unchanged by the grouping
        self.assertEqual(dec['staff']['totals']['pending_ops'], 1)

    def test_validation_rules(self):
        self.settle_nov()
        with self.assertRaises(ValidationError):                                  # same date
            sett.create_settlement(self.conn, day='2026-11-23', label_year=2026, label_month=12, today=TODAY)
        with self.assertRaises(ValidationError):                                  # same label
            sett.create_settlement(self.conn, day='2026-12-05', label_year=2026, label_month=11, confirm_pending=True, today=TODAY)
        with self.assertRaises(ValidationError):                                  # future
            sett.create_settlement(self.conn, day='2026-12-31', label_year=2026, label_month=12, confirm_pending=True, today=TODAY)
        with self.assertRaises(ValidationError):                                  # pending staff expenses need confirmation
            sett.create_settlement(self.conn, day='2026-12-08', label_year=2026, label_month=12, today=TODAY)
        sid = sett.create_settlement(self.conn, day='2026-12-08', label_year=2026, label_month=12, confirm_pending=True, today=TODAY)
        self.assertEqual(self.conn.execute('SELECT closing FROM custody_settlements WHERE id=?', (sid,)).fetchone()[0], 470.0)

    def test_delete_settlement_recarries_balances_without_touching_entries(self):
        sid = self.settle_nov()
        entries_before = self.conn.execute('SELECT COUNT(*) FROM cash_entries').fetchone()[0]
        sett.delete_settlement(self.conn, sid)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM cash_entries').fetchone()[0], entries_before)
        self.assertEqual(len(sett.build_chain(self.conn, TODAY)), 1)
        with self.assertRaises(NotFound):
            sett.delete_settlement(self.conn, sid)

    def test_recalculate_reports_what_changed(self):
        self.settle_nov()
        self.conn.execute('UPDATE cash_entries SET cash_out=0 WHERE id=?', (self.ids['nov_exp'],))     # -200 expense removed
        changes = sett.recalculate_settlement_chain(self.conn)
        self.assertEqual([(c['old_closing'], c['new_closing']) for c in changes], [(920.0, 1120.0)])


class CancellationTests(Base):
    def test_cancel_manager_expense_inside_a_closed_settlement(self):
        self.settle_nov()
        rid = self.request('cash', self.ids['nov_exp'])
        result = canc.review_request(self.conn, rid, 'cancel', manager_note='صرف مكرر', actor='المدير', now_str='2026-12-10T10:00:00')
        self.assertEqual(result['status'], 'rejected')
        row = self.conn.execute('SELECT * FROM cash_entries WHERE id=?', (self.ids['nov_exp'],)).fetchone()
        self.assertEqual((row['cash_out'], row['is_cancelled'], row['cancelled_by'], row['cancel_reason']), (0.0, 1, 'المدير', 'صرف مكرر'))   # row kept, effect reversed
        self.assertEqual(self.closing(11), 1120.0)                                   # 920 + 200 returned to the closed period
        self.assertEqual(self.closing(12), 670.0)                                    # and carried into the current period
        log = self.conn.execute('SELECT * FROM staff_cash_review_log WHERE request_id=?', (rid,)).fetchone()
        self.assertEqual((log['action'], log['actor_name'], log['cancel_reason']), ('cancel', 'المدير', 'صرف مكرر'))
        self.assertEqual(json.loads(log['old_value'])['cash_out'], 200.0)           # old value kept
        self.assertEqual(json.loads(log['new_value'])['cash_out'], 0.0)             # new value
        self.assertEqual(json.loads(log['new_value'])['settlements_recalculated'][0]['new_closing'], 1120.0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cash_audit WHERE action='staff_review_cancel' AND record_id=?", (self.ids['nov_exp'],)).fetchone()[0], 1)

    def test_cancel_custody_handover_neutralises_custody_and_rejects_pending(self):
        self.settle_nov()
        rid = self.request('cash', self.ids['dec_custody'])
        result = canc.review_request(self.conn, rid, 'cancel', manager_note='عهدة بالخطأ', actor='المدير')
        adv = self.conn.execute('SELECT * FROM staff_advances WHERE id=?', (self.ids['adv_dec'],)).fetchone()
        self.assertEqual(adv['amount_cents'], 0)                                     # was impossible before: CHECK(amount_cents>0)
        self.assertIn('ملغاة', adv['note'])
        pend = self.conn.execute("SELECT status FROM staff_spending WHERE advance_id=?", (self.ids['adv_dec'],)).fetchall()
        self.assertEqual({p[0] for p in pend}, {'rejected'})                         # pending spending rejected automatically
        recalc = result['after']['custody_recalculation']
        self.assertEqual((recalc['handed'], recalc['recalculated_remaining']), (0.0, 0.0))
        self.assertEqual(self.closing(12), 870.0)                                    # 920 - 50 manager only; the 400 custody is gone
        self.assertEqual(cust.employee_balance(self.conn, 1)['remaining'], 15000)     # only the Nov custody remains

    def test_cancel_custody_with_approved_spending_leaves_employee_owing(self):
        rid = self.request('cash', self.ids['nov_custody'])
        result = canc.review_request(self.conn, rid, 'cancel', manager_note='إلغاء', actor='المدير')
        self.assertEqual(result['after']['custody_recalculation']['recalculated_remaining'], -150.0)   # 0 - 130 spent - 20 returned

    def test_cancel_custody_return(self):
        rid = self.request('cash', self.ids['nov_return'])
        canc.review_request(self.conn, rid, 'cancel', manager_note='مرتجع خاطئ', actor='المدير')
        self.assertEqual(self.conn.execute('SELECT amount_cents FROM advance_returns WHERE id=?', (self.ids['ret'],)).fetchone()[0], 0)
        self.assertEqual(cust.advance_summary(self.conn, self.ids['adv_nov'])[0], 17000)

    def test_cancel_employee_spending(self):
        self.settle_nov()
        rid = self.request('spending', self.ids['sp1'])
        result = canc.review_request(self.conn, rid, 'cancel', manager_note='فاتورة غير صحيحة', actor='المدير')
        self.assertEqual(self.conn.execute('SELECT status FROM staff_spending WHERE id=?', (self.ids['sp1'],)).fetchone()[0], 'rejected')
        self.assertEqual(result['after']['recalculated_employee_remaining'], 230.0)
        self.assertEqual(cust.advance_summary(self.conn, self.ids['adv_nov'])[0], 23000)

    def test_double_cancel_missing_and_decided(self):
        rid = self.request('cash', self.ids['nov_exp'])
        canc.review_request(self.conn, rid, 'cancel', manager_note='x', actor='م')
        with self.assertRaises(Conflict):                                            # request already decided
            canc.review_request(self.conn, rid, 'cancel', manager_note='x', actor='م')
        rid2 = self.request('cash', self.ids['nov_exp'])
        with self.assertRaises(ValidationError):                                     # movement already cancelled
            canc.review_request(self.conn, rid2, 'cancel', manager_note='x', actor='م')
        with self.assertRaises(NotFound):
            canc.review_request(self.conn, 9999, 'cancel', manager_note='x', actor='م')
        with self.assertRaises(ValidationError):                                     # reason required
            canc.review_request(self.conn, self.request('cash', self.ids['dec_exp']), 'cancel', manager_note='', actor='م')

    def test_everything_or_nothing(self):
        self.settle_nov()
        rid = self.request('cash', self.ids['nov_exp'])
        with mock.patch.object(canc, 'record_cash_audit', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                canc.review_request(self.conn, rid, 'cancel', manager_note='x', actor='م')
        row = self.conn.execute('SELECT cash_out,is_cancelled FROM cash_entries WHERE id=?', (self.ids['nov_exp'],)).fetchone()
        self.assertEqual((row[0], row[1]), (200.0, 0))                               # nothing saved
        self.assertEqual(self.closing(11), 920.0)
        self.assertEqual(self.conn.execute("SELECT status FROM staff_cash_requests WHERE id=?", (rid,)).fetchone()[0], 'pending')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM staff_cash_review_log').fetchone()[0], 0)

    def test_change_cash_entry_moves_between_periods(self):
        self.settle_nov()
        rid = self.request('cash', self.ids['nov_exp'])
        canc.review_request(self.conn, rid, 'change', manager_note='تصحيح', actor='المدير',
                            fields={'entry_date': '2026-12-01', 'description': 'مصروف نوفمبر', 'category': 'مصروفات أخرى', 'cash_in': '0', 'cash_out': '200'})
        self.assertEqual(self.closing(11), 1120.0)
        self.assertEqual(self.closing(12), 670.0 - 200.0)
        with self.assertRaises(ValidationError):                                     # cancelled movements cannot be edited back to life
            canc.cancel_transaction(self.conn, 'cash', self.ids['dec_exp'], actor='م', reason='r')
            canc.edit_cash_entry(self.conn, self.ids['dec_exp'], {'entry_date': '2026-12-02', 'description': 'x', 'cash_in': '0', 'cash_out': '5'})

    def test_change_spending_and_approve_as_is(self):
        rid = self.request('spending', self.ids['sp3'])
        canc.review_request(self.conn, rid, 'change', manager_note='تعديل', actor='المدير',
                            fields={'spend_date': '2026-12-04', 'payee': 'محطة', 'category': 'بنزين', 'description': 'بنزين لسيارة الفرع', 'invoice': 'F1', 'amount': '55.50'})
        row = self.conn.execute('SELECT status,amount_cents FROM staff_spending WHERE id=?', (self.ids['sp3'],)).fetchone()
        self.assertEqual((row[0], row[1]), ('approved', 5550))
        rid2 = self.request('spending', self.ids['sp4'])
        canc.review_request(self.conn, rid2, 'approve', manager_note='', actor='المدير')
        self.assertEqual(self.conn.execute('SELECT status FROM staff_spending WHERE id=?', (self.ids['sp4'],)).fetchone()[0], 'approved')


class AdvanceDecisionTests(Base):
    def advance_request(self):
        return self.conn.execute("INSERT INTO staff_cash_requests(employee_id,kind,amount_cents,purpose) VALUES(2,'advance',50000,'مشتريات')").lastrowid

    def test_approve_creates_expense_and_custody_and_recalculates(self):
        self.settle_nov()
        rid = self.advance_request()
        adv_id = cust.decide_advance_request(self.conn, rid, 'approved', manager_note='موافق', actor='المدير', today=date(2026, 12, 9))
        adv = self.conn.execute('SELECT * FROM staff_advances WHERE id=?', (adv_id,)).fetchone()
        self.assertEqual((adv['employee_id'], adv['amount_cents']), (2, 50000))
        entry = self.conn.execute('SELECT * FROM cash_entries WHERE id=?', (adv['cash_entry_id'],)).fetchone()
        self.assertEqual((entry['cash_out'], entry['category'], entry['entry_date']), (500.0, 'عهدة', '2026-12-09'))
        self.assertEqual(self.closing(12), 470.0 - 500.0)
        req = self.conn.execute('SELECT * FROM staff_cash_requests WHERE id=?', (rid,)).fetchone()
        self.assertEqual((req['status'], req['advance_id'], req['cash_entry_id']), ('approved', adv_id, entry['id']))
        self.assertEqual(self.conn.execute("SELECT action FROM staff_cash_review_log WHERE request_id=?", (rid,)).fetchone()[0], 'approved')

    def test_reject_and_conflict(self):
        rid = self.advance_request()
        self.assertIsNone(cust.decide_advance_request(self.conn, rid, 'rejected', manager_note='لا', actor='المدير'))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM staff_advances').fetchone()[0], 2)
        with self.assertRaises(Conflict):
            cust.decide_advance_request(self.conn, rid, 'approved', actor='المدير')
        with self.assertRaises(ValidationError):
            cust.decide_advance_request(self.conn, self.advance_request(), 'maybe')
        with self.assertRaises(NotFound):
            cust.decide_advance_request(self.conn, 9999, 'approved')


class SpendingDateTests(Base):
    def test_moving_both_parts_of_a_split_operation_changes_the_period(self):
        self.settle_nov()
        before = sett.build_chain(self.conn, TODAY)
        self.assertEqual(before[0]['staff']['totals']['pending'], 0)
        moved = cust.update_spending_date(self.conn, [self.ids['sp3'], self.ids['sp4']], '2026-11-20', actor='المدير', today=TODAY)
        self.assertEqual(moved, 2)
        after = sett.build_chain(self.conn, TODAY)
        self.assertEqual(after[0]['staff']['totals']['pending'], 10000)            # now inside the closed November period
        self.assertEqual(after[1]['staff']['totals']['pending'], 0)
        self.assertEqual(len(after[0]['staff']['spending_grouped']), 3)            # 2 approved + the merged petrol operation
        row = self.conn.execute('SELECT amount_cents,status FROM staff_spending WHERE id=?', (self.ids['sp3'],)).fetchone()
        self.assertEqual((row[0], row[1]), (6000, 'pending'))                      # amount and status untouched
        audit = self.conn.execute("SELECT old_value,new_value FROM cash_audit WHERE action='spending_date_update' ORDER BY id").fetchall()
        self.assertEqual(len(audit), 2)
        self.assertIn('2026-12-04', audit[0][0])
        self.assertIn('2026-11-20', audit[0][1])

    def test_validation(self):
        with self.assertRaises(ValidationError):
            cust.update_spending_date(self.conn, [self.ids['sp1']], 'not-a-date', actor='م', today=TODAY)
        with self.assertRaises(ValidationError):
            cust.update_spending_date(self.conn, [self.ids['sp1']], '2027-01-01', actor='م', today=TODAY)
        with self.assertRaises(NotFound):
            cust.update_spending_date(self.conn, [9999], '2026-11-20', actor='م', today=TODAY)
        with self.assertRaises(ValidationError):
            cust.update_spending_date(self.conn, [], '2026-11-20', actor='م', today=TODAY)


class CommonTests(unittest.TestCase):
    def test_to_cents(self):
        self.assertEqual(to_cents('12.345'), 1235)
        self.assertEqual(to_cents('1,000'), 100000)
        for bad in ('0', '-5', 'abc', ''):
            with self.assertRaises(ValidationError):
                to_cents(bad)
        self.assertEqual(to_cents('0', allow_zero=True), 0)


if __name__ == '__main__':
    unittest.main()
