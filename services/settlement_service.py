"""Settlement periods (كشف فترات التسوية): movements by real date, saved opening/closing balances carried forward.

* A settlement dated D closes everything after the previous settlement up to and including D.
* Each settlement stores its opening and closing balance; the closing balance is the next period's opening.
* month_id is only a floor (older imported sheets have unreliable dates and never enter a period).
* Original treasury entries are never modified here.
"""
from datetime import date

from . import NotFound, ValidationError
from .common import day_after, day_before, label_text, norm_name, transaction
from .custody_service import employee_balances

STATUS_KEYS = ('pending', 'approved', 'rejected')


# ---------------------------------------------------------------- base + movements
def base_row(conn):
    return conn.execute('SELECT * FROM cash_period_base WHERE id=1').fetchone()


def ensure_period_base(conn, start_date='2026-10-25'):
    """Seed data (not schema): when no statement start is configured, start at `start_date` with the opening balance of
    the Nov-2026 sheet; then fill the saved balances of any settlement that still lacks them. Idempotent."""
    if not base_row(conn):
        month = conn.execute('SELECT * FROM cash_months WHERE year=2026 AND month=11').fetchone()
        if month:
            conn.execute('INSERT INTO cash_period_base(id,start_date,opening,first_month_id,note) VALUES(1,?,?,?,?)',
                         (start_date, month['opening'], month['id'], 'بداية الكشف: رصيد أول مدة نوفمبر 2026'))
    refresh_snapshots(conn, only_missing=True)


def entries_between(conn, base, prev_end, end):
    """Movements by ACTUAL date: (prev_end, end]; the first period starts at the base date (inclusive)."""
    where, args = ['month_id>=?'], [base['first_month_id']]
    if prev_end:
        where.append('entry_date>?')
        args.append(prev_end)
    else:
        where.append('entry_date>=?')
        args.append(base['start_date'])
    if end:
        where.append('entry_date<=?')
        args.append(end)
    return conn.execute('SELECT * FROM cash_entries WHERE ' + ' AND '.join(where) + ' ORDER BY entry_date,id', args).fetchall()


def cash_totals(conn, entries):
    linked = {r[0] for r in conn.execute('SELECT cash_entry_id FROM staff_advances WHERE cash_entry_id IS NOT NULL')}
    cash_in = sum(e['cash_in'] for e in entries)
    cash_out = sum(e['cash_out'] for e in entries)
    custody = sum(e['cash_out'] for e in entries if e['id'] in linked or e['category'] == 'عهدة')
    return {'cash_in': round(cash_in, 2), 'cash_out': round(cash_out, 2),
            'custody_out': round(custody, 2), 'manager_out': round(cash_out - custody, 2)}


def refresh_snapshots(conn, only_missing=False, from_date=None):
    """Save opening/closing balances; the saved closing becomes the next opening (carry-forward)."""
    base = base_row(conn)
    if not base:
        return
    opening = round(float(base['opening'] or 0), 2)
    prev = None
    for s in conn.execute('SELECT * FROM custody_settlements ORDER BY settle_date, id').fetchall():
        t = cash_totals(conn, entries_between(conn, base, prev, s['settle_date']))
        need = (s['closing'] is None) if only_missing else (from_date is None or s['settle_date'] >= from_date)
        if need:
            closing = round(opening + t['cash_in'] - t['cash_out'], 2)
            conn.execute('UPDATE custody_settlements SET period_start=?, opening=?, cash_in=?, manager_out=?, custody_out=?, closing=? WHERE id=?',
                         (day_after(prev) if prev else base['start_date'], opening, t['cash_in'], t['manager_out'], t['custody_out'], closing, s['id']))
        else:
            # the next period must start from this period's real closing even when it is not recalculated
            closing = round(opening + t['cash_in'] - t['cash_out'], 2) if s['closing'] is None else float(s['closing'])
        opening = closing
        prev = s['settle_date']


def recalculate_settlement_chain(conn, from_date=None):
    """Recompute closed settlements (and therefore the current period's opening). Returns what changed, for the audit trail."""
    before = {r['id']: (r['closing'], label_text(r['label_year'], r['label_month']))
              for r in conn.execute('SELECT id,closing,label_year,label_month FROM custody_settlements')}
    refresh_snapshots(conn, only_missing=False, from_date=from_date)
    changes = []
    for r in conn.execute('SELECT id,closing FROM custody_settlements ORDER BY settle_date,id'):
        old, label = before.get(r['id'], (None, ''))
        if old is None or abs(float(old) - float(r['closing'])) > 0.005:
            changes.append({'settlement_id': r['id'], 'label': label, 'old_closing': old, 'new_closing': r['closing']})
    return changes


# ---------------------------------------------------------------- employees' side (separate from the manager's expenses)
def rng(col, start, end):
    sql, args = [], []
    if start:
        sql.append(col + '>?')
        args.append(start)
    if end:
        sql.append(col + '<=?')
        args.append(end)
    return (' AND '.join(sql) or '1=1'), args


def group_spending(rows):
    """One line per real operation: the same date/employee/payee/item/description/invoice/status is shown once with the
    summed amount, even when it was split across two custodies. Totals are never changed by this grouping."""
    groups = {}
    for x in rows:
        key = tuple(norm_name(str(x[k] or '')) for k in ('spend_date', 'employee', 'payee', 'category', 'description', 'invoice', 'status'))
        g = groups.get(key)
        if not g:
            g = groups[key] = {'id': x['id'], 'ids': [], 'spend_date': x['spend_date'], 'employee': x['employee'], 'payee': x['payee'], 'category': x['category'],
                               'description': x['description'], 'invoice': x['invoice'], 'status': x['status'], 'amount_cents': 0, 'parts': []}
        g['amount_cents'] += x['amount_cents']
        g['parts'].append(x['amount_cents'])
        g['ids'].append(x['id'])
    return list(groups.values())


def staff_report(conn, start, end):
    w, a = rng('a.paid_date', start, end)
    advances = conn.execute('SELECT a.*,e.name employee FROM staff_advances a JOIN employees e ON e.id=a.employee_id WHERE ' + w + ' ORDER BY a.paid_date,a.id', a).fetchall()
    w, a = rng('s.spend_date', start, end)
    spending = conn.execute('SELECT s.*,e.name employee FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id JOIN employees e ON e.id=a.employee_id WHERE ' + w + ' ORDER BY s.spend_date,s.id', a).fetchall()
    w, a = rng('r.return_date', start, end)
    returns = conn.execute('SELECT r.*,e.name employee FROM advance_returns r JOIN staff_advances a ON a.id=r.advance_id JOIN employees e ON e.id=a.employee_id WHERE ' + w + ' ORDER BY r.return_date,r.id', a).fetchall()
    t = {'handed': sum(x['amount_cents'] for x in advances), 'returned': sum(x['amount_cents'] for x in returns)}
    for k in STATUS_KEYS:
        t[k] = sum(x['amount_cents'] for x in spending if x['status'] == k)
    t['pending_count'] = sum(1 for x in spending if x['status'] == 'pending')
    grouped = group_spending(spending)
    t['pending_ops'] = sum(1 for x in grouped if x['status'] == 'pending')
    return {'advances': advances, 'spending': spending, 'spending_grouped': grouped, 'returns': returns, 'totals': t,
            'balances': employee_balances(conn, end)}


# ---------------------------------------------------------------- the chain of periods
def build_chain(conn, today=None):
    """Closed periods (saved balances) followed by the current period; None when no base is set."""
    base = base_row(conn)
    if not base:
        return None
    today = today or date.today()
    chain, prev, opening = [], None, base['opening']
    floor = day_before(base['start_date'])
    for s in conn.execute('SELECT * FROM custody_settlements ORDER BY settle_date,id').fetchall():
        ents = entries_between(conn, base, prev, s['settle_date'])
        t = cash_totals(conn, ents)
        live = round(opening + t['cash_in'] - t['cash_out'], 2)
        saved = s['closing'] is not None
        p = {'id': s['id'], 'row': s, 'closed': True, 'number': s['label_month'], 'year': s['label_year'],
             'label': label_text(s['label_year'], s['label_month']), 'start': day_after(prev) if prev else base['start_date'],
             'end': s['settle_date'], 'lower': prev or floor,
             'opening': s['opening'] if saved else opening, 'cash_in': s['cash_in'] if saved else t['cash_in'],
             'manager_out': s['manager_out'] if saved else t['manager_out'], 'custody_out': s['custody_out'] if saved else t['custody_out'],
             'closing': s['closing'] if saved else live, 'live_closing': live,
             'drift': saved and abs(live - s['closing']) > 0.005, 'entries': ents}
        p['cash_out'] = round(p['manager_out'] + p['custody_out'], 2)
        chain.append(p)
        opening, prev = p['closing'], s['settle_date']
    ents = entries_between(conn, base, prev, None)
    t = cash_totals(conn, ents)
    ny, nm = today.year, today.month
    if chain:
        ly, lm = chain[-1]['year'], chain[-1]['number']
        nxt = (ly + 1, 1) if lm == 12 else (ly, lm + 1)
        ny, nm = max((ny, nm), nxt)
    chain.append({'id': None, 'closed': False, 'number': nm, 'year': ny, 'label': label_text(ny, nm),
                  'start': day_after(prev) if prev else base['start_date'], 'end': None, 'lower': prev or floor,
                  'opening': opening, 'cash_in': t['cash_in'], 'manager_out': t['manager_out'], 'custody_out': t['custody_out'],
                  'cash_out': t['cash_out'], 'closing': round(opening + t['cash_in'] - t['cash_out'], 2),
                  'live_closing': None, 'drift': False, 'entries': ents})
    for p in chain:
        p['staff'] = staff_report(conn, p['lower'], p['end'])
        t = p['staff']['totals']
        p['staff_spent'] = round((t['approved'] + t['pending']) / 100, 2)          # employees' real spending (approved + pending)
        p['actual_expenses'] = round(p['manager_out'] + p['staff_spent'], 2)       # manager + employees; custody not counted twice
        p['staff_remaining'] = round(sum(b['remaining'] for b in p['staff']['balances']) / 100, 2)   # custody still held by employees
    return chain


# ---------------------------------------------------------------- commands
def validate_new(conn, base, chain, day, label_year, label_month, confirm_pending, must_follow_last=False, today=None):
    """Return an error message, or None when a settlement dated `day` may be created."""
    today = today or date.today()
    if not day:
        return 'تاريخ التسوية غير صالح.'
    if day > today.isoformat():
        return 'لا يمكن تحديد تسوية بتاريخ مستقبلي.'
    if day < base['start_date']:
        return 'تاريخ التسوية قبل بداية الكشف (' + base['start_date'] + ').'
    if not 2000 <= label_year <= 2100 or not 1 <= label_month <= 12:
        return 'شهر التسوية غير صالح.'
    if conn.execute('SELECT 1 FROM custody_settlements WHERE settle_date=?', (day,)).fetchone():
        return 'توجد تسوية مسجلة بنفس التاريخ.'
    if conn.execute('SELECT 1 FROM custody_settlements WHERE label_year=? AND label_month=?', (label_year, label_month)).fetchone():
        return 'توجد تسوية مسجلة بالفعل باسم ' + label_text(label_year, label_month) + '؛ اختر شهرًا آخر.'
    closed = [p for p in chain if p['closed']]
    last = closed[-1]['end'] if closed else None
    if must_follow_last and last and day <= last:
        return 'تاريخ التسوية الجديدة يجب أن يكون بعد آخر تسوية (' + last + ').'
    prev = conn.execute('SELECT MAX(settle_date) d FROM custody_settlements WHERE settle_date<?', (day,)).fetchone()['d']
    pending = staff_report(conn, prev or day_before(base['start_date']), day)['totals']['pending_count']
    if pending and not confirm_pending:
        return f'يوجد {pending} مصروف معلق لموظفين لم تتم مراجعته ضمن هذه الفترة. راجعه أولًا أو أكّد التسوية رغم وجوده.'
    return None


def create_settlement(conn, *, day, label_year, label_month, note='', created_by='', cash_entry_id=None,
                      confirm_pending=False, must_follow_last=False, today=None):
    """Validate and create a settlement, then recompute the saved balances from it onward. Returns its id."""
    base = base_row(conn)
    if not base:
        raise ValidationError('لم يُضبط بدء الكشف بعد.')
    err = validate_new(conn, base, build_chain(conn, today), day, label_year, label_month, confirm_pending, must_follow_last, today)
    if err:
        raise ValidationError(err)
    with transaction(conn):
        new_id = conn.execute('INSERT INTO custody_settlements(settle_date,cash_entry_id,label_year,label_month,note,created_by) VALUES(?,?,?,?,?,?)',
                              (day, cash_entry_id, label_year, label_month, (note or '').strip()[:300], created_by)).lastrowid
        refresh_snapshots(conn, from_date=day)
    return new_id


def delete_settlement(conn, settlement_id):
    """Remove only the settlement marker; later periods are re-carried. Treasury movements are untouched."""
    row = conn.execute('SELECT settle_date FROM custody_settlements WHERE id=?', (settlement_id,)).fetchone()
    if not row:
        raise NotFound('التسوية غير موجودة.')
    with transaction(conn):
        conn.execute('DELETE FROM custody_settlements WHERE id=?', (settlement_id,))
        refresh_snapshots(conn, from_date=row['settle_date'])


def set_period_base(conn, *, start_date, opening, first_month_id):
    if not conn.execute('SELECT 1 FROM cash_months WHERE id=?', (first_month_id,)).fetchone() or abs(opening) > 1e12:
        raise ValidationError('بيانات بداية الكشف غير صالحة.')
    with transaction(conn):
        conn.execute('INSERT OR REPLACE INTO cash_period_base(id,start_date,opening,first_month_id,note) VALUES(1,?,?,?,?)',
                     (start_date, round(float(opening), 2), first_month_id, 'ضبط يدوي'))
        refresh_snapshots(conn)
