"""Cash, Allowances, and Staff Requests SQLite repositories and UnitOfWork."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

from smart.infrastructure.db.sqlite_uow import SQLiteCashReadRepo, SQLiteCustodyRepo, SQLiteSettlementRepo, open_sqlite


def row_dict(row: Mapping[str, Any] | sqlite3.Row | None) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()} if row else {}


def ensure_cancellation_schema(conn: sqlite3.Connection) -> None:
    """Additive non-destructive schema columns for cancellation audit trail."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(cash_entries)")}
    for col, col_type in (
        ("is_cancelled", "INTEGER NOT NULL DEFAULT 0"),
        ("cancelled_at", "TEXT"),
        ("cancelled_by", "TEXT NOT NULL DEFAULT ''"),
        ("cancel_reason", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE cash_entries ADD COLUMN {col} {col_type}")

    log_cols = {r["name"] for r in conn.execute("PRAGMA table_info(staff_cash_review_log)")}
    for col, col_type in (
        ("old_value", "TEXT NOT NULL DEFAULT '{}'"),
        ("new_value", "TEXT NOT NULL DEFAULT '{}'"),
        ("actor_name", "TEXT NOT NULL DEFAULT ''"),
        ("action_at", "TEXT"),
        ("cancel_reason", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in log_cols:
            conn.execute(f"ALTER TABLE staff_cash_review_log ADD COLUMN {col} {col_type}")


class SQLiteCashWriteRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def get_or_create_month(self, year: int, month: int, *, create: bool = False) -> sqlite3.Row | None:
        row = self._c.execute(
            "SELECT * FROM cash_months WHERE year=? AND month=?", (year, month)
        ).fetchone()
        if row or not create:
            return row
        prior = self._c.execute(
            "SELECT * FROM cash_months WHERE (year < ? OR (year = ? AND month < ?)) "
            "ORDER BY year DESC, month DESC LIMIT 1",
            (year, year, month),
        ).fetchone()
        opening = 0.0
        if prior:
            delta_row = self._c.execute(
                "SELECT COALESCE(SUM(cash_in - cash_out), 0) AS d FROM cash_entries WHERE month_id=?",
                (prior["id"],),
            ).fetchone()
            opening = round(float(prior["opening"]) + float(delta_row["d"]), 2)
        self._c.execute(
            "INSERT INTO cash_months(year, month, opening, note) VALUES(?, ?, ?, ?)",
            (year, month, opening, "رصيد افتتاحي مبدئي من آخر شهر سابق مسجل؛ راجعه قبل الاعتماد"),
        )
        return self._c.execute(
            "SELECT * FROM cash_months WHERE year=? AND month=?", (year, month)
        ).fetchone()

    def get_month_by_id(self, month_id: int) -> sqlite3.Row | None:
        return self._c.execute("SELECT * FROM cash_months WHERE id=?", (month_id,)).fetchone()

    def get_entry(self, entry_id: int) -> sqlite3.Row | None:
        return self._c.execute("SELECT * FROM cash_entries WHERE id=?", (entry_id,)).fetchone()

    def get_entry_in_month(self, entry_id: int, month_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT * FROM cash_entries WHERE id=? AND month_id=?", (entry_id, month_id)
        ).fetchone()

    def get_entry_with_period(self, entry_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT e.*, m.year, m.month FROM cash_entries e "
            "JOIN cash_months m ON m.id = e.month_id WHERE e.id=?",
            (entry_id,),
        ).fetchone()

    def is_entry_linked_to_custody(self, entry_id: int) -> bool:
        row = self._c.execute(
            "SELECT 1 FROM staff_advances WHERE cash_entry_id=? "
            "UNION SELECT 1 FROM advance_returns WHERE cash_entry_id=?",
            (entry_id, entry_id),
        ).fetchone()
        return row is not None

    def update_month_opening(self, month_id: int, opening: float, note: str, old_opening: float) -> None:
        self._c.execute(
            "UPDATE cash_months SET opening=?, opening_manual=1, note=? WHERE id=?",
            (opening, note, month_id),
        )
        self.add_audit(
            "opening",
            month_id,
            {"opening": old_opening},
            {"opening": opening, "note": note},
        )

    def insert_entry(self, month_id: int, entry_data: dict[str, Any]) -> int:
        cur = self._c.execute(
            """INSERT INTO cash_entries(
                   month_id, entry_date, raw_date, date_quality, voucher,
                   description, category, cash_in, cash_out, warning, note,
                   cash_source, payee, payment_method, invoice_no
               ) VALUES(?, ?, ?, 'exact', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                month_id,
                entry_data["entry_date"],
                entry_data["entry_date"],
                entry_data["voucher"],
                entry_data["description"],
                entry_data["category"],
                entry_data["cash_in"],
                entry_data["cash_out"],
                entry_data["warning"],
                entry_data["note"],
                entry_data["cash_source"],
                entry_data["payee"],
                entry_data["payment_method"],
                entry_data["invoice_no"],
            ),
        )
        return int(cur.lastrowid)

    def update_entry(self, entry_id: int, month_id: int, entry_data: dict[str, Any], old_row: Mapping[str, Any]) -> None:
        self._c.execute(
            """UPDATE cash_entries
               SET month_id=?, entry_date=?, raw_date=?, date_quality='exact', voucher=?,
                   description=?, category=?, cash_in=?, cash_out=?, warning=?, note=?,
                   cash_source=?, payee=?, payment_method=?, invoice_no=?
               WHERE id=?""",
            (
                month_id,
                entry_data["entry_date"],
                old_row["raw_date"],
                entry_data["voucher"],
                entry_data["description"],
                entry_data["category"],
                entry_data["cash_in"],
                entry_data["cash_out"],
                entry_data["warning"],
                entry_data["note"],
                entry_data["cash_source"],
                entry_data["payee"],
                entry_data["payment_method"],
                entry_data["invoice_no"],
                entry_id,
            ),
        )
        self.add_audit(
            "edit",
            entry_id,
            row_dict(old_row),
            {
                "date": entry_data["entry_date"],
                "voucher": entry_data["voucher"],
                "description": entry_data["description"],
                "category": entry_data["category"],
                "cash_in": entry_data["cash_in"],
                "cash_out": entry_data["cash_out"],
                "note": entry_data["note"],
            },
        )

    def cancel_entry(
        self, entry_id: int, cancelled_at: str, cancelled_by: str, reason: str, new_note: str
    ) -> dict[str, Any]:
        self._c.execute(
            """UPDATE cash_entries
               SET cash_in=0, cash_out=0, is_cancelled=1, cancelled_at=?, cancelled_by=?, cancel_reason=?, note=?
               WHERE id=?""",
            (cancelled_at, cancelled_by, reason, new_note, entry_id),
        )
        return row_dict(self.get_entry(entry_id))

    def delete_entry(self, entry_id: int, old_row: Mapping[str, Any]) -> None:
        self.add_audit("delete", entry_id, row_dict(old_row), {})
        self._c.execute("DELETE FROM cash_entries WHERE id=?", (entry_id,))

    def add_audit(self, action: str, record_id: int, old_value: Any, new_value: Any) -> None:
        self._c.execute(
            "INSERT INTO cash_audit(action, record_id, old_value, new_value) VALUES(?, ?, ?, ?)",
            (
                action,
                record_id,
                json.dumps(old_value, ensure_ascii=False, default=str),
                json.dumps(new_value, ensure_ascii=False, default=str),
            ),
        )

    def add_line_item(
        self,
        entry_id: int,
        item_name: str,
        quantity: float,
        unit: str,
        unit_price: float,
        category: str,
        notes: str,
    ) -> int:
        cur = self._c.execute(
            "INSERT INTO cash_line_items(entry_id, item_name, quantity, unit, unit_price, category, notes) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (entry_id, item_name, quantity, unit, unit_price, category, notes),
        )
        self.add_audit("add_item", entry_id, {}, {"item": item_name, "quantity": quantity, "unit_price": unit_price})
        return int(cur.lastrowid)

    def delete_line_item(self, line_id: int, entry_id: int) -> bool:
        old = self._c.execute(
            "SELECT * FROM cash_line_items WHERE id=? AND entry_id=?", (line_id, entry_id)
        ).fetchone()
        if not old:
            return False
        self.add_audit("delete_item", entry_id, row_dict(old), {})
        self._c.execute("DELETE FROM cash_line_items WHERE id=?", (line_id,))
        return True

    def add_category(self, name: str) -> None:
        self._c.execute("INSERT OR IGNORE INTO cash_categories(name) VALUES(?)", (name,))

    def has_import_hash(self, sha256: str) -> bool:
        return bool(self._c.execute("SELECT 1 FROM cash_imports WHERE sha256=?", (sha256,)).fetchone())

    def insert_import_bundle(self, bundle: Mapping[str, Any]) -> bool:
        if self.has_import_hash(bundle["hash"]):
            return False
        yr, mon = int(bundle["year"]), int(bundle["month"])
        existing = self._c.execute("SELECT * FROM cash_months WHERE year=? AND month=?", (yr, mon)).fetchone()
        if existing and self._c.execute("SELECT 1 FROM cash_entries WHERE month_id=?", (existing["id"],)).fetchone():
            raise ValueError(f"{yr}-{mon:02d}: الشهر يحتوي بالفعل على حركات؛ لن يتم دمج الملف تلقائيًا خوفًا من التكرار")
        if existing:
            mid = int(existing["id"])
            self._c.execute(
                "UPDATE cash_months SET opening=?, opening_manual=1, source_file=?, source_hash=?, source_closing=? WHERE id=?",
                (bundle["opening"], bundle["source_file"], bundle["hash"], bundle["source_closing"], mid),
            )
        else:
            mid = int(
                self._c.execute(
                    "INSERT INTO cash_months(year, month, opening, opening_manual, source_closing, source_file, source_hash) "
                    "VALUES(?, ?, ?, 1, ?, ?, ?)",
                    (yr, mon, bundle["opening"], bundle["source_closing"], bundle["source_file"], bundle["hash"]),
                ).lastrowid
            )
        for tx in bundle["transactions"]:
            self._c.execute(
                """INSERT INTO cash_entries(
                       month_id, entry_date, raw_date, date_quality, voucher, description, category,
                       cash_in, cash_out, category_details, other_details, source_balance, source_row, warning, note
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    mid,
                    tx["entry_date"],
                    tx["raw_date"],
                    tx["date_quality"],
                    tx["document_no"],
                    tx["description"],
                    tx["category"],
                    tx["cash_in"],
                    tx["cash_out"],
                    json.dumps(tx["details"], ensure_ascii=False),
                    tx["other_details"],
                    str(tx["source_balance"] or ""),
                    tx["row"],
                    tx["warning"],
                    tx["note"],
                ),
            )
        self._c.execute(
            "INSERT INTO cash_imports(sha256, filename, year, month, record_count) VALUES(?, ?, ?, ?, ?)",
            (bundle["hash"], bundle["source_file"], yr, mon, len(bundle["transactions"])),
        )
        return True


class SQLiteAllowancesRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def get_active_employee(self, employee_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT id, name FROM employees WHERE id=? AND active=1", (employee_id,)
        ).fetchone()

    def get_advance(self, advance_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT a.*, e.name FROM staff_advances a JOIN employees e ON e.id = a.employee_id WHERE a.id=?",
            (advance_id,),
        ).fetchone()

    def get_advance_by_cash_entry(self, entry_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT * FROM staff_advances WHERE cash_entry_id=?", (entry_id,)
        ).fetchone()

    def get_return_by_cash_entry(self, entry_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT * FROM advance_returns WHERE cash_entry_id=?", (entry_id,)
        ).fetchone()

    def advance_totals(self, advance_id: int) -> tuple[int, int, int] | None:
        adv = self._c.execute("SELECT amount_cents FROM staff_advances WHERE id=?", (advance_id,)).fetchone()
        if not adv:
            return None
        spent = self._c.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS s FROM staff_spending WHERE advance_id=? AND status != 'rejected'",
            (advance_id,),
        ).fetchone()["s"]
        returned = self._c.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS s FROM advance_returns WHERE advance_id=?",
            (advance_id,),
        ).fetchone()["s"]
        return int(adv["amount_cents"]), int(spent), int(returned)

    def employee_advances_ordered(self, employee_id: int) -> list[dict[str, int]]:
        rows = self._c.execute(
            "SELECT id FROM staff_advances WHERE employee_id=? ORDER BY paid_date, id", (employee_id,)
        ).fetchall()
        out: list[dict[str, int]] = []
        for row in rows:
            totals = self.advance_totals(int(row["id"]))
            if totals:
                amt, spent, returned = totals
                out.append(
                    {"id": int(row["id"]), "amount": amt, "spent": spent, "returns": returned, "remaining": amt - spent - returned}
                )
        return out

    def create_advance(
        self, employee_id: int, amount_cents: int, paid_date: str, cash_entry_id: int, voucher: str, note: str
    ) -> int:
        cur = self._c.execute(
            "INSERT INTO staff_advances(employee_id, amount_cents, paid_date, cash_entry_id, voucher, note) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (employee_id, amount_cents, paid_date, cash_entry_id, voucher, note),
        )
        return int(cur.lastrowid)

    def add_spending(
        self,
        advance_id: int,
        spend_date: str,
        payee: str,
        category: str,
        description: str,
        invoice: str,
        amount_cents: int,
        note: str,
    ) -> int:
        cur = self._c.execute(
            "INSERT INTO staff_spending(advance_id, spend_date, payee, category, description, invoice, amount_cents, note) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (advance_id, spend_date, payee, category, description, invoice, amount_cents, note),
        )
        return int(cur.lastrowid)

    def get_spending(self, spend_id: int) -> sqlite3.Row | None:
        return self._c.execute("SELECT * FROM staff_spending WHERE id=?", (spend_id,)).fetchone()

    def get_spending_for_employee(self, spend_id: int, employee_id: int) -> sqlite3.Row | None:
        return self._c.execute(
            "SELECT s.* FROM staff_spending s JOIN staff_advances a ON a.id = s.advance_id "
            "WHERE s.id=? AND a.employee_id=?",
            (spend_id, employee_id),
        ).fetchone()

    def update_spending_status(self, spend_id: int, status: str, review_note: str | None = None, reviewed_at: str | None = None) -> None:
        if review_note is not None and reviewed_at is not None:
            self._c.execute(
                "UPDATE staff_spending SET status=?, reviewed_at=?, review_note=? WHERE id=?",
                (status, reviewed_at, review_note, spend_id),
            )
        else:
            self._c.execute(
                "UPDATE staff_spending SET status=?, reviewed_at=CURRENT_TIMESTAMP WHERE id=?",
                (status, spend_id),
            )

    def update_spending_full(
        self,
        spend_id: int,
        *,
        spend_date: str,
        payee: str,
        category: str,
        description: str,
        invoice: str,
        amount_cents: int,
        reviewed_at: str,
        review_note: str,
    ) -> dict[str, Any]:
        self._c.execute(
            """UPDATE staff_spending
               SET spend_date=?, payee=?, category=?, description=?, invoice=?, amount_cents=?,
                   status='approved', reviewed_at=?, review_note=?
               WHERE id=?""",
            (spend_date, payee, category, description, invoice, amount_cents, reviewed_at, review_note, spend_id),
        )
        return row_dict(self.get_spending(spend_id))

    def add_return(self, advance_id: int, amount_cents: int, return_date: str, cash_entry_id: int, note: str) -> int:
        cur = self._c.execute(
            "INSERT INTO advance_returns(advance_id, amount_cents, return_date, cash_entry_id, note) "
            "VALUES(?, ?, ?, ?, ?)",
            (advance_id, amount_cents, return_date, cash_entry_id, note),
        )
        return int(cur.lastrowid)

    def update_advance_from_cash_edit(self, advance_id: int, amount_cents: int, paid_date: str) -> None:
        self._c.execute(
            "UPDATE staff_advances SET amount_cents=?, paid_date=? WHERE id=?",
            (amount_cents, paid_date, advance_id),
        )

    def update_return_from_cash_edit(self, return_id: int, amount_cents: int, return_date: str) -> None:
        self._c.execute(
            "UPDATE advance_returns SET amount_cents=?, return_date=? WHERE id=?",
            (amount_cents, return_date, return_id),
        )

    def cancel_advance_and_pending_spending(self, advance_id: int, badge: str, now_iso: str, reason: str) -> None:
        self._c.execute(
            """UPDATE staff_advances
               SET amount_cents = 0,
                   note = CASE WHEN note = '' THEN ? ELSE note || ' | ' || ? END
               WHERE id = ?""",
            (badge, badge, advance_id),
        )
        reject_note = f"مرفوض تلقائيًا لإلغاء العهدة ({reason})"
        self._c.execute(
            """UPDATE staff_spending
               SET status = 'rejected',
                   reviewed_at = ?,
                   review_note = CASE WHEN review_note = '' THEN ? ELSE review_note || ' | ' || ? END
               WHERE advance_id = ? AND status = 'pending'""",
            (now_iso, reject_note, reject_note, advance_id),
        )

    def cancel_return(self, return_id: int, badge: str) -> None:
        self._c.execute(
            """UPDATE advance_returns
               SET amount_cents = 0,
                   note = CASE WHEN note = '' THEN ? ELSE note || ' | ' || ? END
               WHERE id = ?""",
            (badge, badge, return_id),
        )


class SQLiteRequestsRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def add_advance_request(self, employee_id: int, amount_cents: int, purpose: str) -> int:
        cur = self._c.execute(
            "INSERT INTO staff_cash_requests(employee_id, kind, amount_cents, purpose) VALUES(?, 'advance', ?, ?)",
            (employee_id, amount_cents, purpose),
        )
        return int(cur.lastrowid)

    def add_review_request(
        self, employee_id: int, target_type: str, target_id: int, note: str, snapshot: dict[str, Any]
    ) -> int:
        cur = self._c.execute(
            """INSERT INTO staff_cash_requests(
                   employee_id, kind, spending_id, cash_entry_id, note, target_type, target_id, target_snapshot
               ) VALUES(?, 'review', ?, ?, ?, ?, ?, ?)""",
            (
                employee_id,
                target_id if target_type == "spending" else None,
                target_id if target_type == "cash" else None,
                note,
                target_type,
                target_id,
                json.dumps(snapshot, ensure_ascii=False, default=str),
            ),
        )
        return int(cur.lastrowid)

    def get_request(self, request_id: int, *, kind: str | None = None) -> sqlite3.Row | None:
        if kind:
            return self._c.execute(
                "SELECT * FROM staff_cash_requests WHERE id=? AND kind=?", (request_id, kind)
            ).fetchone()
        return self._c.execute("SELECT * FROM staff_cash_requests WHERE id=?", (request_id,)).fetchone()

    def decide_request(
        self,
        request_id: int,
        status: str,
        decided_at: str,
        decided_by: str,
        manager_note: str,
        decision_action: str,
        *,
        advance_id: int | None = None,
    ) -> None:
        self._c.execute(
            """UPDATE staff_cash_requests
               SET status=?, decided_at=?, decided_by=?, manager_note=?, decision_action=?,
                   advance_id=COALESCE(?, advance_id)
               WHERE id=? AND status='pending'""",
            (status, decided_at, decided_by, manager_note, decision_action, advance_id, request_id),
        )

    def log_review_decision(
        self,
        *,
        request_id: int,
        target_type: str,
        target_id: int,
        action: str,
        actor_name: str,
        before: dict[str, Any],
        after: dict[str, Any],
        manager_note: str,
        now_iso: str,
        cancel_reason: str = "",
    ) -> None:
        before_json = json.dumps(before, ensure_ascii=False, default=str)
        after_json = json.dumps(after, ensure_ascii=False, default=str)
        self._c.execute(
            """INSERT INTO staff_cash_review_log
               (request_id, target_type, target_id, action, actor, before_json, after_json, note,
                old_value, new_value, actor_name, action_at, cancel_reason)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                request_id,
                target_type,
                target_id,
                action,
                actor_name,
                before_json,
                after_json,
                manager_note,
                before_json,
                after_json,
                actor_name,
                now_iso,
                cancel_reason,
            ),
        )


class SQLiteCashOpsUoW:
    """Unified UnitOfWork for Cash + Allowances + Requests + Settlement snapshot refreshes."""

    def __init__(self, db_path: Path | str, timeout_seconds: int = 30, *, immediate: bool = False) -> None:
        self._db_path = db_path
        self._timeout = timeout_seconds
        self._immediate = immediate
        self.conn: sqlite3.Connection | None = None
        self.cash_write: SQLiteCashWriteRepo
        self.cash: SQLiteCashReadRepo
        self.custody: SQLiteCustodyRepo
        self.settlements: SQLiteSettlementRepo
        self.allowances: SQLiteAllowancesRepo
        self.requests: SQLiteRequestsRepo

    def __enter__(self) -> "SQLiteCashOpsUoW":
        self.conn = open_sqlite(self._db_path, self._timeout)
        if self._immediate:
            self.conn.isolation_level = None
            self.conn.execute("BEGIN IMMEDIATE")
        self.cash_write = SQLiteCashWriteRepo(self.conn)
        self.cash = SQLiteCashReadRepo(self.conn)
        self.custody = SQLiteCustodyRepo(self.conn)
        self.settlements = SQLiteSettlementRepo(self.conn)
        self.allowances = SQLiteAllowancesRepo(self.conn)
        self.requests = SQLiteRequestsRepo(self.conn)
        return self

    def ensure_cancellation_schema(self) -> None:
        assert self.conn is not None
        ensure_cancellation_schema(self.conn)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        assert self.conn is not None
        try:
            if exc_type is not None:
                self.conn.rollback()
        finally:
            self.conn.close()
            self.conn = None

    def commit(self) -> None:
        assert self.conn is not None
        self.conn.commit()

    def rollback(self) -> None:
        assert self.conn is not None
        self.conn.rollback()
