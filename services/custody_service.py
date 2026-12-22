"""Employee custody (العهد): the ONE place that knows how remaining / spent / returned are calculated.

remaining = handed - spent (pending + approved, never rejected) - returned
Used by the custody screens, the staff pages, the settlement statement and the cancellation flow.
"""
from datetime import date

from . import Conflict, NotFound, ValidationError
from .audit_service import record_cash_audit, record_review, row_dict
from .common import norm_name, now_iso, transaction
from .ledger_service import get_month


def advance_summary(conn, advance_id):
    """(remaining, spent, returned) in cents for one custody."""
    spent = conn.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM staff_spending WHERE advance_id=? AND status!='rejected'", (advance_id,)).fetchone()['s']
    returned = conn.execute('SELECT COALESCE(SUM(amount_cents),0) s FROM advance_returns WHERE advance_id=?', (advance_id,)).fetchone()['s']
    amount = conn.execute('SELECT amount_cents FROM staff_advances WHERE id=?', (advance_id,)).fetchone()
    return (amount['amount_cents'] - spent - returned, spent, returned) if amount else (0, 0, 0)


def employee_balance(conn, employee_id):
    """All of one employee's custodies, oldest first, plus combined totals (cents)."""
    rows = conn.execute('SELECT id FROM staff_advances WHERE employee_id=? ORDER BY paid_date,id', (employee_id,)).fetchall()
    balance = {'received': 0, 'spent': 0, 'returns': 0, 'remaining': 0, 'advances': []}
    for row in rows:
        remaining, spent, returned = advance_summary(conn, row['id'])
        balance['received'] += remaining + spent + returned
        balance['spent'] += spent
        balance['returns'] += returned
        balance['remaining'] += remaining
        balance['advances'].append({'id': row['id'], 'remaining': remaining})
    return balance


def employee_balances(conn, end=None):
    """One line per person (same-name employees merged) up to date `end` inclusive; same formula as advance_summary."""
    args = [end] if end else []

    def cond(col):
        return (' AND ' + col + '<=?') if end else ''
    handed = {r['i']: r['v'] for r in conn.execute('SELECT a.employee_id i,SUM(a.amount_cents) v FROM staff_advances a WHERE 1=1' + cond('a.paid_date') + ' GROUP BY a.employee_id', args)}
    spent = {r['i']: r['v'] for r in conn.execute("SELECT a.employee_id i,SUM(s.amount_cents) v FROM staff_spending s JOIN staff_advances a ON a.id=s.advance_id WHERE s.status<>'rejected'" + cond('s.spend_date') + ' GROUP BY a.employee_id', args)}
    returned = {r['i']: r['v'] for r in conn.execute('SELECT a.employee_id i,SUM(r.amount_cents) v FROM advance_returns r JOIN staff_advances a ON a.id=r.advance_id WHERE 1=1' + cond('r.return_date') + ' GROUP BY a.employee_id', args)}
    names = {r['id']: r['name'] for r in conn.execute('SELECT id,name FROM employees')}
    merged = {}
    for i in handed:
        key = norm_name(names.get(i, '—'))
        row = merged.setdefault(key, {'name': names.get(i, '—'), 'handed': 0, 'spent': 0, 'returned': 0})
        row['handed'] += handed[i]
        row['spent'] += spent.get(i, 0)
        row['returned'] += returned.get(i, 0)
    out = sorted(merged.values(), key=lambda r: r['name'])
    for r in out:
        r['remaining'] = r['handed'] - r['spent'] - r['returned']
    return out


def recalculate_custody_on_cancel(conn, entry_id, *, actor, now_str, reason):
    """A treasury movement was cancelled: neutralise the custody / return linked to it and recompute the employee's balance.

    Returns a dict describing the recalculation, or None when the movement is not linked to custody.
    """
    adv = conn.execute('SELECT * FROM staff_advances WHERE cash_entry_id=?', (entry_id,)).fetchone()
    if adv:
        mark = f'[ملغاة بتاريخ {now_str} بواسطة {actor} — السبب: {reason}]'
        conn.execute("UPDATE staff_advances SET amount_cents=0, note=CASE WHEN note='' THEN ? ELSE note||' | '||? END WHERE id=?", (mark, mark, adv['id']))
        auto = f'مرفوض تلقائيًا لإلغاء العهدة ({reason})'
        conn.execute("UPDATE staff_spending SET status='rejected', reviewed_at=?, review_note=CASE WHEN review_note='' THEN ? ELSE review_note||' | '||? END WHERE advance_id=? AND status='pending'",
                     (now_str, auto, auto, adv['id']))
        remaining, spent, returned = advance_summary(conn, adv['id'])
        return {'advance_id': adv['id'], 'employee_id': adv['employee_id'], 'handed': 0.0,
                'spent': spent / 100.0, 'returned': returned / 100.0, 'recalculated_remaining': remaining / 100.0}
    ret = conn.execute('SELECT * FROM advance_returns WHERE cash_entry_id=?', (entry_id,)).fetchone()
    if ret:
        mark = f'[ملغى بتاريخ {now_str} بواسطة {actor} — السبب: {reason}]'
        conn.execute("UPDATE advance_returns SET amount_cents=0, note=CASE WHEN note='' THEN ? ELSE note||' | '||? END WHERE id=?", (mark, mark, ret['id']))
        parent = conn.execute('SELECT id, employee_id FROM staff_advances WHERE id=?', (ret['advance_id'],)).fetchone()
        if parent:
            remaining, spent, returned = advance_summary(conn, parent['id'])
            return {'advance_id': parent['id'], 'employee_id': parent['employee_id'],
                    'spent': spent / 100.0, 'returned': returned / 100.0, 'recalculated_remaining': remaining / 100.0}
    return None


def decide_advance_request(conn, request_id, decision, *, manager_note='', actor='manager', today=None):
    """Manager decision on an employee's new-custody request.

    approved -> a treasury expense (category عهدة) + a custody for the employee are created in the same transaction;
    rejected -> only the request is closed. Returns the new advance id (or None).
    """
    if decision not in ('approved', 'rejected'):
        raise ValidationError('قرار غير صالح.')
    today = today or date.today()
    with transaction(conn):
        r = conn.execute('SELECT * FROM staff_cash_requests WHERE id=?', (request_id,)).fetchone()
        if not r:
            raise NotFound('الطلب غير موجود.')
        if r['kind'] != 'advance':
            raise ValidationError('هذا طلب مراجعة وليس طلب عهدة؛ استخدم أزرار المراجعة.')
        if r['status'] != 'pending':
            raise Conflict('تم البت في هذا الطلب سابقًا.')
        advance_id = None
        entry_id = None
        if decision == 'approved':
            employee = conn.execute('SELECT name FROM employees WHERE id=? AND active=1', (r['employee_id'],)).fetchone()
            if not employee:
                raise ValidationError('الموظف غير موجود أو غير نشط.')
            month = get_month(conn, today.year, today.month, True)
            cur = conn.execute('''INSERT INTO cash_entries(month_id,entry_date,description,category,cash_in,cash_out,payee,voucher,note)
                VALUES(?,?,?,'عهدة',0,?,?,?,?)''', (month['id'], today.isoformat(), 'عهدة معتمدة للموظف ' + employee['name'], r['amount_cents'] / 100,
                                                      employee['name'], f'REQ-{request_id}', r['purpose']))
            entry_id = cur.lastrowid
            advance_id = conn.execute('INSERT INTO staff_advances(employee_id,amount_cents,paid_date,cash_entry_id,voucher,note) VALUES(?,?,?,?,?,?)',
                                      (r['employee_id'], r['amount_cents'], today.isoformat(), entry_id, f'REQ-{request_id}', r['purpose'])).lastrowid
        now = now_iso()
        conn.execute('''UPDATE staff_cash_requests SET status=?,decided_at=?,decided_by=?,manager_note=?,advance_id=?,cash_entry_id=?,decision_action=?
                        WHERE id=? AND status='pending' ''', (decision, now, actor, manager_note, advance_id, entry_id, decision, request_id))
        after = row_dict(conn.execute('SELECT * FROM staff_cash_requests WHERE id=?', (request_id,)).fetchone())
        record_review(conn, request_id=request_id, target_type='advance', target_id=advance_id, action=decision, actor=actor,
                      before=row_dict(r), after=after, note=manager_note, at=now)
        if entry_id:   # the new expense may fall inside an already closed settlement period
            from .settlement_service import recalculate_settlement_chain
            recalculate_settlement_chain(conn)
    return advance_id


def update_spending_date(conn, spending_ids, new_date, *, actor, today=None):
    """Move employee expense rows (all parts of one split operation) to another date, e.g. to put them in the right settlement.

    Amounts, status and custody never change; the old and new dates are kept in the audit table. Returns the number of rows moved.
    """
    today = today or date.today()
    try:
        day = date.fromisoformat((new_date or '').strip())
    except ValueError:
        raise ValidationError('تاريخ المصروف غير صحيح.')
    if day > today:
        raise ValidationError('لا يمكن أن يكون تاريخ المصروف مستقبليًا.')
    ids = sorted({int(i) for i in spending_ids})
    if not ids or len(ids) > 20:
        raise ValidationError('لم يتم تحديد مصروف.')
    with transaction(conn):
        rows = [conn.execute('SELECT * FROM staff_spending WHERE id=?', (i,)).fetchone() for i in ids]
        if any(r is None for r in rows):
            raise NotFound('مصروف غير موجود.')
        for r in rows:
            if r['spend_date'] != day.isoformat():
                conn.execute('UPDATE staff_spending SET spend_date=? WHERE id=?', (day.isoformat(), r['id']))
                record_cash_audit(conn, action='spending_date_update', record_id=r['id'],
                                  before={'spend_date': r['spend_date']}, after={'spend_date': day.isoformat(), 'changed_by': actor})
    return len(ids)
