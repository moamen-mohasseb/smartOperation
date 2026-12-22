"""Audit trail: every review decision keeps the old value, the new value, who did it, when and why."""
import json

from .common import now_iso


def to_json(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def row_dict(row):
    return {k: row[k] for k in row.keys()} if row is not None else {}


def record_review(conn, *, request_id, target_type, target_id, action, actor, before, after, note='', cancel_reason='', at=None):
    """Write one line to the manager review log (staff_cash_review_log)."""
    at = at or now_iso()
    old, new = to_json(before), to_json(after)
    conn.execute(
        '''INSERT INTO staff_cash_review_log
           (request_id,target_type,target_id,action,actor,before_json,after_json,note,old_value,new_value,actor_name,action_at,cancel_reason)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (request_id, target_type, target_id, action, actor, old, new, note, old, new, actor, at, cancel_reason))


def record_cash_audit(conn, *, action, record_id, before, after):
    """Write one line to the treasury audit table (cash_audit)."""
    conn.execute('INSERT INTO cash_audit(action,record_id,old_value,new_value) VALUES(?,?,?,?)',
                 (action, record_id, to_json(before), to_json(after)))
