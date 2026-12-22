"""Review decisions on treasury movements and employee expenses: approve as is, change, or cancel.

Cancelling never deletes the original record: the movement stays in the ledger with zero effect, marked cancelled with
who / when / why.  The whole decision (effect on the movement, on the employee's custody, on the settlement balances
and the audit trail) happens in ONE transaction: either everything is saved or nothing is.
"""
from datetime import date
from decimal import Decimal

from . import Conflict, NotFound, ValidationError
from .audit_service import record_cash_audit, record_review, row_dict
from .common import money_float, now_iso, to_cents, transaction
from .custody_service import advance_summary, recalculate_custody_on_cancel
from .ledger_service import get_month
from .settlement_service import base_row, recalculate_settlement_chain


def _target_of(request_row):
    target_type = request_row['target_type'] or ('cash' if request_row['cash_entry_id'] else 'spending')
    target_id = request_row['target_id'] or request_row['cash_entry_id'] or request_row['spending_id']
    return target_type, target_id


# ---------------------------------------------------------------- cancel
def cancel_transaction(conn, target_type, target_id, *, actor, reason, now_str=None):
    """Cancel a treasury movement ('cash') or an employee expense ('spending'). Returns (before, after)."""
    now_str = now_str or now_iso()
    reason = (reason or 'إلغاء بقرار المدير').strip()
    with transaction(conn):
        if target_type == 'spending':
            old = conn.execute('SELECT * FROM staff_spending WHERE id=?', (target_id,)).fetchone()
            if not old:
                raise NotFound('المصروف غير موجود.')
            if old['status'] == 'rejected':
                raise ValidationError('المصروف ملغى بالفعل.')
            before = row_dict(old)
            conn.execute("UPDATE staff_spending SET status='rejected', reviewed_at=?, review_note=? WHERE id=?",
                         (now_str, f'ملغى بواسطة {actor} بتاريخ {now_str} — السبب: {reason}', target_id))
            after = row_dict(conn.execute('SELECT * FROM staff_spending WHERE id=?', (target_id,)).fetchone())
            owner = conn.execute('SELECT employee_id FROM staff_advances WHERE id=?', (old['advance_id'],)).fetchone()
            remaining, _spent, _returned = advance_summary(conn, old['advance_id'])
            after.update({'employee_id': owner['employee_id'] if owner else None, 'recalculated_employee_remaining': remaining / 100.0,
                          'cancelled_by': actor, 'cancelled_at': now_str, 'cancel_reason': reason})
            after['settlements_recalculated'] = recalculate_settlement_chain(conn)
            return before, after
        if target_type != 'cash':
            raise ValidationError('نوع الحركة غير مدعوم.')
        old = conn.execute('SELECT * FROM cash_entries WHERE id=?', (target_id,)).fetchone()
        if not old:
            raise NotFound('الحركة غير موجودة.')
        if old['is_cancelled']:
            raise ValidationError('الحركة ملغاة بالفعل.')
        before = row_dict(old)
        badge = f'[ملغاة بتاريخ {now_str} بواسطة {actor} — السبب: {reason}]'
        note = f"{old['note']} {badge}".strip() if old['note'] else badge
        # keep the original row, reverse its financial effect
        conn.execute('UPDATE cash_entries SET cash_in=0, cash_out=0, is_cancelled=1, cancelled_at=?, cancelled_by=?, cancel_reason=?, note=? WHERE id=?',
                     (now_str, actor, reason, note, target_id))
        custody = recalculate_custody_on_cancel(conn, target_id, actor=actor, now_str=now_str, reason=reason)
        after = row_dict(conn.execute('SELECT * FROM cash_entries WHERE id=?', (target_id,)).fetchone())
        after.update({'cancelled_by': actor, 'cancelled_at': now_str, 'cancel_reason': reason})
        if custody:
            after['custody_recalculation'] = custody
        after['settlements_recalculated'] = recalculate_settlement_chain(conn)
        record_cash_audit(conn, action='staff_review_cancel', record_id=target_id, before=before, after=after)
        return before, after


# ---------------------------------------------------------------- change
def edit_cash_entry(conn, target_id, fields):
    """Correct a treasury movement (date, text, amount). `fields` holds the manager's new values as strings."""
    old = conn.execute('SELECT * FROM cash_entries WHERE id=?', (target_id,)).fetchone()
    if not old:
        raise NotFound('الحركة غير موجودة.')
    if old['is_cancelled']:
        raise ValidationError('الحركة ملغاة؛ لا يمكن تعديلها.')
    day = (fields.get('entry_date') or '').strip()
    try:
        day_obj = date.fromisoformat(day)
    except ValueError:
        raise ValidationError('تاريخ الحركة غير صحيح.')
    description = (fields.get('description') or '').strip()[:1000]
    if not description:
        raise ValidationError('البيان مطلوب.')
    category = (fields.get('category') or '').strip()[:120] or 'مصروفات أخرى'
    voucher = (fields.get('voucher') or '').strip()[:120]
    payee = (fields.get('payee') or '').strip()[:200]
    note = (fields.get('note') or '').strip()[:1500]
    cash_in = money_float(fields.get('cash_in', '0'))
    cash_out = money_float(fields.get('cash_out', '0'))
    if (cash_in > 0) == (cash_out > 0):
        raise ValidationError('يجب إدخال وارد أو منصرف فقط، وليس الاثنين معًا أو تركهما صفرًا.')
    base = base_row(conn)
    if base and day < base['start_date']:
        raise ValidationError('لا يمكن نقل الحركة إلى تاريخ يسبق بداية كشف التسويات (' + base['start_date'] + ').')
    month = get_month(conn, day_obj.year, day_obj.month, True)
    advance = conn.execute('SELECT * FROM staff_advances WHERE cash_entry_id=?', (target_id,)).fetchone()
    if advance:
        used = conn.execute("SELECT COALESCE(SUM(amount_cents),0) v FROM staff_spending WHERE advance_id=? AND status<>'rejected'", (advance['id'],)).fetchone()['v']
        returned = conn.execute('SELECT COALESCE(SUM(amount_cents),0) v FROM advance_returns WHERE advance_id=?', (advance['id'],)).fetchone()['v']
        new_cents = int(Decimal(str(cash_out)) * 100)
        if cash_in or not cash_out:
            raise ValidationError('حركة تسليم العهدة يجب أن تظل منصرفًا.')
        if new_cents < used + returned:
            raise ValidationError('لا يمكن تخفيض العهدة إلى أقل من المصروف والمرتجع المسجلين.')
        conn.execute('UPDATE staff_advances SET amount_cents=?, paid_date=? WHERE id=?', (new_cents, day, advance['id']))
    ret = conn.execute('SELECT * FROM advance_returns WHERE cash_entry_id=?', (target_id,)).fetchone()
    if ret:
        if cash_out or not cash_in:
            raise ValidationError('حركة المرتجع يجب أن تظل واردًا.')
        conn.execute('UPDATE advance_returns SET amount_cents=?, return_date=? WHERE id=?', (int(Decimal(str(cash_in)) * 100), day, ret['id']))
    before = row_dict(old)
    conn.execute('UPDATE cash_entries SET month_id=?, entry_date=?, voucher=?, description=?, category=?, payee=?, cash_in=?, cash_out=?, note=? WHERE id=?',
                 (month['id'], day, voucher, description, category, payee, cash_in, cash_out, note, target_id))
    after = row_dict(conn.execute('SELECT * FROM cash_entries WHERE id=?', (target_id,)).fetchone())
    after['settlements_recalculated'] = recalculate_settlement_chain(conn)
    record_cash_audit(conn, action='staff_review_edit', record_id=target_id, before=before, after=after)
    return before, after


def edit_spending(conn, target_id, fields, *, manager_note, now_str):
    old = conn.execute('SELECT * FROM staff_spending WHERE id=?', (target_id,)).fetchone()
    if not old:
        raise NotFound('المصروف غير موجود.')
    day = (fields.get('spend_date') or '').strip()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValidationError('تاريخ المصروف غير صحيح.')
    payee = (fields.get('payee') or '').strip()[:200]
    category = (fields.get('category') or '').strip()[:120]
    description = (fields.get('description') or '').strip()[:1000]
    invoice = (fields.get('invoice') or '').strip()[:120]
    amount = to_cents(fields.get('amount'))
    if not payee or not category or not description:
        raise ValidationError('المستفيد والبند والبيان حقول مطلوبة.')
    before = row_dict(old)
    conn.execute("UPDATE staff_spending SET spend_date=?, payee=?, category=?, description=?, invoice=?, amount_cents=?, status='approved', reviewed_at=?, review_note=? WHERE id=?",
                 (day, payee, category, description, invoice, amount, now_str, 'تم التعديل والاعتماد: ' + manager_note, target_id))
    after = row_dict(conn.execute('SELECT * FROM staff_spending WHERE id=?', (target_id,)).fetchone())
    after['settlements_recalculated'] = recalculate_settlement_chain(conn)
    return before, after


def _approve_as_is(conn, target_type, target_id, now_str):
    table = 'cash_entries' if target_type == 'cash' else 'staff_spending'
    row = conn.execute(f'SELECT * FROM {table} WHERE id=?', (target_id,)).fetchone()   # table name from a fixed pair above
    if not row:
        raise NotFound('الحركة غير موجودة.')
    before = row_dict(row)
    if target_type == 'spending' and row['status'] == 'pending':
        conn.execute("UPDATE staff_spending SET status='approved', reviewed_at=?, review_note='اعتماد كما هو بعد طلب المراجعة' WHERE id=?", (now_str, target_id))
        row = conn.execute('SELECT * FROM staff_spending WHERE id=?', (target_id,)).fetchone()
    return before, row_dict(row)


# ---------------------------------------------------------------- the manager's decision on a review request
def review_request(conn, request_id, action, *, manager_note='', actor='المدير', fields=None, now_str=None):
    """Apply the manager's decision (approve | change | cancel) on a review request. Returns a summary dict."""
    if action not in ('approve', 'change', 'cancel'):
        raise ValidationError('إجراء غير صالح.')
    manager_note = (manager_note or '').strip()[:1500]
    if action in ('change', 'cancel') and not manager_note:
        raise ValidationError('يرجى كتابة سبب التعديل أو الإلغاء.')
    fields = fields or {}
    now_str = now_str or now_iso()
    with transaction(conn):
        r = conn.execute("SELECT * FROM staff_cash_requests WHERE id=? AND kind='review'", (request_id,)).fetchone()
        if not r:
            raise NotFound('الطلب غير موجود.')
        if r['status'] != 'pending':
            raise Conflict('تم البت في هذا الطلب سابقًا.')
        target_type, target_id = _target_of(r)
        if action == 'approve':
            before, after = _approve_as_is(conn, target_type, target_id, now_str)
            status = 'approved'
        elif action == 'change':
            if target_type == 'cash':
                before, after = edit_cash_entry(conn, target_id, fields)
            elif target_type == 'spending':
                before, after = edit_spending(conn, target_id, fields, manager_note=manager_note, now_str=now_str)
            else:
                raise ValidationError('نوع الحركة غير مدعوم.')
            status = 'approved'
        else:
            before, after = cancel_transaction(conn, target_type, target_id, actor=actor, reason=manager_note or r['note'], now_str=now_str)
            status = 'rejected'
        conn.execute('UPDATE staff_cash_requests SET status=?, decided_at=?, decided_by=?, manager_note=?, decision_action=? WHERE id=?',
                     (status, now_str, actor, manager_note, action, request_id))
        record_review(conn, request_id=request_id, target_type=target_type, target_id=target_id, action=action, actor=actor,
                      before=before, after=after, note=manager_note, cancel_reason=manager_note if action == 'cancel' else '', at=now_str)
    return {'action': action, 'target_type': target_type, 'target_id': target_id, 'status': status, 'before': before, 'after': after}
