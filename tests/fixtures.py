"""Test database for the service layer: the real column layout of the treasury / custody tables, small deterministic data.

Scenario (pounds):  base 2026-10-25, opening 1000.
  Nov 2026: +500 deposit (11-02), -200 manager expense (11-05), -300 custody to Ahmed (11-10), -100 manager (11-20), +20 custody return (11-18)
  -> settlement 11 on 2026-11-23: closing = 1000 + 520 - 600 = 920
  Dec 2026: -50 manager (12-02), -400 custody to Ahmed (12-03)  -> current period opening 920
  Employee spending: Ahmed 80 + 50 approved on the Nov custody, 60 + 40 pending on the Dec custody (one operation split in two).
"""
import os
import sqlite3
import tempfile

import migrations

SCHEMA = '''
CREATE TABLE employees(id INTEGER PRIMARY KEY, name TEXT NOT NULL, role_id INTEGER NOT NULL DEFAULT 1, branch TEXT, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE cash_months(id INTEGER PRIMARY KEY, year INTEGER NOT NULL, month INTEGER NOT NULL, opening REAL NOT NULL DEFAULT 0, opening_manual INTEGER NOT NULL DEFAULT 0,
    source_closing REAL, source_file TEXT, source_hash TEXT, note TEXT NOT NULL DEFAULT '', UNIQUE(year,month));
CREATE TABLE cash_entries(id INTEGER PRIMARY KEY, month_id INTEGER NOT NULL REFERENCES cash_months(id) ON DELETE CASCADE, entry_date TEXT NOT NULL,
    raw_date TEXT NOT NULL DEFAULT '', date_quality TEXT NOT NULL DEFAULT 'exact', voucher TEXT NOT NULL DEFAULT '', description TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'مصروفات أخرى', cash_in REAL NOT NULL DEFAULT 0 CHECK(cash_in>=0), cash_out REAL NOT NULL DEFAULT 0 CHECK(cash_out>=0),
    category_details TEXT NOT NULL DEFAULT '[]', other_details TEXT NOT NULL DEFAULT '', source_balance TEXT NOT NULL DEFAULT '', source_row INTEGER,
    warning TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, cash_source TEXT NOT NULL DEFAULT '',
    payee TEXT NOT NULL DEFAULT '', payment_method TEXT NOT NULL DEFAULT '', invoice_no TEXT NOT NULL DEFAULT '', settled_id INTEGER);
CREATE TABLE cash_audit(id INTEGER PRIMARY KEY, changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, action TEXT NOT NULL, record_id INTEGER, old_value TEXT, new_value TEXT);
CREATE TABLE staff_advances(id INTEGER PRIMARY KEY, employee_id INTEGER NOT NULL REFERENCES employees(id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents>0), paid_date TEXT NOT NULL, cash_entry_id INTEGER REFERENCES cash_entries(id),
    voucher TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX ix_advances_employee ON staff_advances(employee_id);
CREATE TABLE staff_spending(id INTEGER PRIMARY KEY, advance_id INTEGER NOT NULL REFERENCES staff_advances(id), spend_date TEXT NOT NULL,
    payee TEXT NOT NULL, category TEXT NOT NULL, description TEXT NOT NULL, invoice TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL CHECK(amount_cents>0), status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, reviewed_at TEXT, review_note TEXT NOT NULL DEFAULT '');
CREATE TABLE advance_returns(id INTEGER PRIMARY KEY, advance_id INTEGER NOT NULL REFERENCES staff_advances(id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents>0), return_date TEXT NOT NULL, cash_entry_id INTEGER REFERENCES cash_entries(id), note TEXT NOT NULL DEFAULT '');
'''


def connect(path):
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _entry(conn, month_id, day, description, category='مصروفات أخرى', cash_in=0.0, cash_out=0.0, payee=''):
    return conn.execute('INSERT INTO cash_entries(month_id,entry_date,description,category,cash_in,cash_out,payee) VALUES(?,?,?,?,?,?,?)',
                        (month_id, day, description, category, cash_in, cash_out, payee)).lastrowid


def make_db(path=None):
    """Create the schema + migrations + scenario data. Returns (path, ids dict)."""
    if path is None:
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        os.unlink(path)
    conn = connect(path)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO employees(id,name) VALUES(1,'أحمد'),(2,'محمود')")
    conn.execute("INSERT INTO cash_months(id,year,month,opening) VALUES(1,2026,11,1000),(2,2026,12,0)")
    conn.close()
    migrations.run(path)           # cancellation columns, zero-allowed custody, settlement tables
    conn = connect(path)
    from services.settlement_service import ensure_period_base
    ensure_period_base(conn)       # base row (2026-10-25, opening 1000)
    ids = {}
    ids['deposit'] = _entry(conn, 1, '2026-11-02', 'إيداع من الفرع الرئيسي', 'إيداع', cash_in=500)
    ids['nov_exp'] = _entry(conn, 1, '2026-11-05', 'مصروف نوفمبر', cash_out=200)
    ids['nov_custody'] = _entry(conn, 1, '2026-11-10', 'عهدة للموظف أحمد', 'عهدة', cash_out=300, payee='أحمد')
    ids['nov_return'] = _entry(conn, 1, '2026-11-18', 'مرتجع عهدة', 'مرتجع عهدة', cash_in=20, payee='أحمد')
    ids['nov_exp2'] = _entry(conn, 1, '2026-11-20', 'مصروف نوفمبر 2', cash_out=100)
    ids['dec_exp'] = _entry(conn, 2, '2026-12-02', 'مصروف ديسمبر', cash_out=50)
    ids['dec_custody'] = _entry(conn, 2, '2026-12-03', 'عهدة للموظف أحمد', 'عهدة', cash_out=400, payee='أحمد')
    ids['adv_nov'] = conn.execute("INSERT INTO staff_advances(employee_id,amount_cents,paid_date,cash_entry_id) VALUES(1,30000,'2026-11-10',?)", (ids['nov_custody'],)).lastrowid
    ids['adv_dec'] = conn.execute("INSERT INTO staff_advances(employee_id,amount_cents,paid_date,cash_entry_id) VALUES(1,40000,'2026-12-03',?)", (ids['dec_custody'],)).lastrowid
    ids['ret'] = conn.execute("INSERT INTO advance_returns(advance_id,amount_cents,return_date,cash_entry_id) VALUES(?,2000,'2026-11-18',?)", (ids['adv_nov'], ids['nov_return'])).lastrowid
    sp = "INSERT INTO staff_spending(advance_id,spend_date,payee,category,description,amount_cents,status) VALUES(?,?,?,?,?,?,?)"
    ids['sp1'] = conn.execute(sp, (ids['adv_nov'], '2026-11-12', 'محطة', 'بنزين', 'بنزين لسيارة الفرع', 8000, 'approved')).lastrowid
    ids['sp2'] = conn.execute(sp, (ids['adv_nov'], '2026-11-15', 'مكتبة', 'مشتريات', 'أدوات مكتبية', 5000, 'approved')).lastrowid
    ids['sp3'] = conn.execute(sp, (ids['adv_dec'], '2026-12-04', 'محطة', 'بنزين', 'بنزين لسيارة الفرع', 6000, 'pending')).lastrowid
    ids['sp4'] = conn.execute(sp, (ids['adv_dec'], '2026-12-04', 'محطة', 'بنزين', 'بنزين لسيارة الفرع', 4000, 'pending')).lastrowid
    conn.close()
    return path, ids
