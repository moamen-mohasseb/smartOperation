"""Unified SQLite connection factory, repositories, and UnitOfWork."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TypeVar

from smart.domain.errors import ConflictError
from smart.domain.reserve.entities import ReserveEntry, ReserveSettings
from smart.domain.settlements.entities import PeriodBase, PeriodSnapshot, SettlementMarker

T = TypeVar("T")


def open_sqlite(db_path: Path | str, timeout_seconds: int = 30) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=timeout_seconds)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {timeout_seconds * 1000}")
    return conn


def run_with_retry(action: Callable[[], T], attempts: int = 5) -> T:
    """Retry short SQLite transactions when SQLite temporarily reports locked/busy."""
    for attempt in range(attempts):
        try:
            return action()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or attempt == attempts - 1:
                raise
            time.sleep(min(0.2 * (attempt + 1), 1.5))
    raise RuntimeError("unreachable")


def _row_to_marker(row: sqlite3.Row) -> SettlementMarker:
    keys = row.keys()
    return SettlementMarker(
        id=row["id"],
        settle_date=row["settle_date"],
        cash_entry_id=row["cash_entry_id"],
        label_year=row["label_year"],
        label_month=row["label_month"],
        note=row["note"] or "",
        created_by=row["created_by"] or "",
        period_start=row["period_start"] if "period_start" in keys else None,
        opening=row["opening"] if "opening" in keys else None,
        cash_in=row["cash_in"] if "cash_in" in keys else None,
        manager_out=row["manager_out"] if "manager_out" in keys else None,
        custody_out=row["custody_out"] if "custody_out" in keys else None,
        closing=row["closing"] if "closing" in keys else None,
    )


def _range_clause(column: str, lower: str | None, end: str | None) -> tuple[str, list[Any]]:
    parts: list[str] = []
    args: list[Any] = []
    if lower:
        parts.append(f"{column} > ?")
        args.append(lower)
    if end:
        parts.append(f"{column} <= ?")
        args.append(end)
    return (" AND ".join(parts) or "1=1"), args


class SQLiteSettlementRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def get_base(self) -> PeriodBase | None:
        try:
            row = self._c.execute("SELECT * FROM cash_period_base WHERE id=1").fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        if row is None:
            return None
        return PeriodBase(
            start_date=row["start_date"],
            opening=float(row["opening"]),
            first_month_id=int(row["first_month_id"]),
            note=row["note"] or "",
        )

    def save_base(self, base: PeriodBase) -> None:
        self._c.execute(
            "INSERT OR REPLACE INTO cash_period_base(id, start_date, opening, first_month_id, note) "
            "VALUES(1, ?, ?, ?, ?)",
            (base.start_date, base.opening, base.first_month_id, base.note),
        )

    def list_markers(self) -> list[SettlementMarker]:
        rows = self._c.execute(
            "SELECT * FROM custody_settlements ORDER BY settle_date, id"
        ).fetchall()
        return [_row_to_marker(r) for r in rows]

    def get_marker(self, marker_id: int) -> SettlementMarker | None:
        row = self._c.execute(
            "SELECT * FROM custody_settlements WHERE id=?", (marker_id,)
        ).fetchone()
        return _row_to_marker(row) if row else None

    def exists_for_date(self, settle_date: str) -> bool:
        return bool(
            self._c.execute(
                "SELECT 1 FROM custody_settlements WHERE settle_date=?", (settle_date,)
            ).fetchone()
        )

    def exists_for_label(self, label_year: int, label_month: int) -> bool:
        return bool(
            self._c.execute(
                "SELECT 1 FROM custody_settlements WHERE label_year=? AND label_month=?",
                (label_year, label_month),
            ).fetchone()
        )

    def last_date_before(self, settle_date: str) -> str | None:
        row = self._c.execute(
            "SELECT MAX(settle_date) AS d FROM custody_settlements WHERE settle_date < ?",
            (settle_date,),
        ).fetchone()
        return row["d"] if row else None

    def closing_for_date(self, settle_date: str) -> float | None:
        row = self._c.execute(
            "SELECT closing FROM custody_settlements WHERE settle_date=?", (settle_date,)
        ).fetchone()
        return float(row["closing"]) if row and row["closing"] is not None else None

    def add_marker(self, marker: SettlementMarker) -> int:
        try:
            cur = self._c.execute(
                "INSERT INTO custody_settlements(settle_date, cash_entry_id, label_year, label_month, note, created_by) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (
                    marker.settle_date,
                    marker.cash_entry_id,
                    marker.label_year,
                    marker.label_month,
                    marker.note,
                    marker.created_by,
                ),
            )
            return int(cur.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ConflictError("توجد تسوية مسجلة بنفس التاريخ أو نفس الشهر.") from exc

    def delete_marker(self, marker_id: int) -> None:
        self._c.execute("DELETE FROM custody_settlements WHERE id=?", (marker_id,))

    def apply_snapshots(self, snapshots: Sequence[PeriodSnapshot]) -> None:
        for snap in snapshots:
            self._c.execute(
                """UPDATE custody_settlements
                   SET period_start=?, opening=?, cash_in=?, manager_out=?, custody_out=?, closing=?
                   WHERE id=?""",
                (
                    snap.period_start,
                    snap.opening,
                    snap.cash_in,
                    snap.manager_out,
                    snap.custody_out,
                    snap.closing,
                    snap.marker_id,
                ),
            )

    def marked_cash_entry_ids(self) -> set[int]:
        return {
            int(r["cash_entry_id"])
            for r in self._c.execute(
                "SELECT cash_entry_id FROM custody_settlements WHERE cash_entry_id IS NOT NULL"
            ).fetchall()
        }


class SQLiteCashReadRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def month_exists(self, month_id: int) -> bool:
        return bool(self._c.execute("SELECT 1 FROM cash_months WHERE id=?", (month_id,)).fetchone())

    def get_month_ym(self, month_id: int) -> tuple[int, int] | None:
        row = self._c.execute("SELECT year, month FROM cash_months WHERE id=?", (month_id,)).fetchone()
        return (int(row["year"]), int(row["month"])) if row else None

    def list_months(self) -> list[Mapping[str, Any]]:
        return self._c.execute("SELECT id, year, month FROM cash_months ORDER BY year, month").fetchall()

    def get_entry(self, entry_id: int) -> Mapping[str, Any] | None:
        return self._c.execute("SELECT * FROM cash_entries WHERE id=?", (entry_id,)).fetchone()

    def entries_between(
        self, first_month_id: int, base_start: str, prev_end: str | None, end: str | None
    ) -> list[Mapping[str, Any]]:
        where = ["month_id >= ?"]
        args: list[Any] = [first_month_id]
        if prev_end:
            where.append("entry_date > ?")
            args.append(prev_end)
        else:
            where.append("entry_date >= ?")
            args.append(base_start)
        if end:
            where.append("entry_date <= ?")
            args.append(end)
        sql = "SELECT * FROM cash_entries WHERE " + " AND ".join(where) + " ORDER BY entry_date, id"
        return self._c.execute(sql, args).fetchall()

    def search_outgoing_entries(
        self, first_month_id: int, date_from: str, date_to: str, query: str, limit: int = 200
    ) -> list[Mapping[str, Any]]:
        sql = "SELECT * FROM cash_entries WHERE cash_out > 0 AND month_id >= ? AND entry_date >= ? AND entry_date <= ?"
        args: list[Any] = [first_month_id, date_from, date_to]
        if query:
            sql += " AND (description LIKE ? OR payee LIKE ? OR category LIKE ? OR voucher LIKE ?)"
            args.extend([f"%{query}%"] * 4)
        sql += f" ORDER BY entry_date DESC, id DESC LIMIT {int(limit)}"
        return self._c.execute(sql, args).fetchall()

    def latest_month_balance_cents(self) -> int:
        month = self._c.execute(
            "SELECT * FROM cash_months ORDER BY year DESC, month DESC LIMIT 1"
        ).fetchone()
        if month is None:
            return 0
        row = self._c.execute(
            "SELECT COALESCE(SUM(cash_in - cash_out), 0) AS total FROM cash_entries WHERE month_id=?",
            (month["id"],),
        ).fetchone()
        return round((float(month["opening"]) + float(row["total"])) * 100)


class SQLiteCustodyRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def linked_cash_entry_ids(self) -> set[int]:
        return {
            int(r[0])
            for r in self._c.execute(
                "SELECT cash_entry_id FROM staff_advances WHERE cash_entry_id IS NOT NULL"
            ).fetchall()
        }

    def advances_between(self, lower: str | None, end: str | None) -> list[Mapping[str, Any]]:
        where, args = _range_clause("a.paid_date", lower, end)
        return self._c.execute(
            f"SELECT a.*, e.name AS employee FROM staff_advances a "
            f"JOIN employees e ON e.id = a.employee_id WHERE {where} ORDER BY a.paid_date, a.id",
            args,
        ).fetchall()

    def spending_between(self, lower: str | None, end: str | None) -> list[Mapping[str, Any]]:
        where, args = _range_clause("s.spend_date", lower, end)
        return self._c.execute(
            f"SELECT s.*, e.name AS employee FROM staff_spending s "
            f"JOIN staff_advances a ON a.id = s.advance_id "
            f"JOIN employees e ON e.id = a.employee_id WHERE {where} ORDER BY s.spend_date, s.id",
            args,
        ).fetchall()

    def returns_between(self, lower: str | None, end: str | None) -> list[Mapping[str, Any]]:
        where, args = _range_clause("r.return_date", lower, end)
        return self._c.execute(
            f"SELECT r.*, e.name AS employee FROM advance_returns r "
            f"JOIN staff_advances a ON a.id = r.advance_id "
            f"JOIN employees e ON e.id = a.employee_id WHERE {where} ORDER BY r.return_date, r.id",
            args,
        ).fetchall()

    def employee_totals(
        self, end: str | None
    ) -> tuple[dict[int, str], dict[int, int], dict[int, int], dict[int, int]]:
        args = [end] if end else []
        cond = (lambda col: f" AND {col} <= ?") if end else (lambda _col: "")
        handed = {
            int(r["i"]): int(r["v"] or 0)
            for r in self._c.execute(
                "SELECT a.employee_id i, COALESCE(SUM(a.amount_cents), 0) v "
                "FROM staff_advances a WHERE 1=1" + cond("a.paid_date") + " GROUP BY a.employee_id",
                args,
            ).fetchall()
        }
        spent = {
            int(r["i"]): int(r["v"] or 0)
            for r in self._c.execute(
                "SELECT a.employee_id i, COALESCE(SUM(s.amount_cents), 0) v "
                "FROM staff_spending s JOIN staff_advances a ON a.id = s.advance_id "
                "WHERE s.status <> 'rejected'" + cond("s.spend_date") + " GROUP BY a.employee_id",
                args,
            ).fetchall()
        }
        returned = {
            int(r["i"]): int(r["v"] or 0)
            for r in self._c.execute(
                "SELECT a.employee_id i, COALESCE(SUM(r.amount_cents), 0) v "
                "FROM advance_returns r JOIN staff_advances a ON a.id = r.advance_id "
                "WHERE 1=1" + cond("r.return_date") + " GROUP BY a.employee_id",
                args,
            ).fetchall()
        }
        names = {
            int(r["id"]): str(r["name"])
            for r in self._c.execute("SELECT id, name FROM employees").fetchall()
        }
        return names, handed, spent, returned

    def update_spending_dates(self, spend_ids: Sequence[int], new_date: str) -> int:
        placeholders = ",".join("?" for _ in spend_ids)
        cur = self._c.execute(
            f"UPDATE staff_spending SET spend_date=? WHERE id IN ({placeholders})",
            [new_date, *spend_ids],
        )
        return int(cur.rowcount)


class SQLiteReserveRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def get_settings(self) -> ReserveSettings | None:
        row = self._c.execute("SELECT * FROM reserve_settings WHERE id=1").fetchone()
        if row is None:
            return None
        return ReserveSettings(
            opening_cents=int(row["opening_cents"]),
            opening_date=str(row["opening_date"]),
        )

    def save_settings(self, settings: ReserveSettings) -> None:
        self._c.execute(
            "INSERT INTO reserve_settings(id, opening_cents, opening_date) VALUES(1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET opening_cents=excluded.opening_cents, opening_date=excluded.opening_date",
            (settings.opening_cents, settings.opening_date),
        )

    def count_entries(self) -> int:
        row = self._c.execute("SELECT COUNT(*) AS x FROM reserve_entries").fetchone()
        return int(row["x"])

    def list_entries(self) -> list[ReserveEntry]:
        rows = self._c.execute("SELECT * FROM reserve_entries ORDER BY date, id").fetchall()
        return [
            ReserveEntry(
                id=int(r["id"]),
                date=str(r["date"]),
                description=str(r["description"]),
                category=str(r["category"] or ""),
                counterparty=str(r["counterparty"] or ""),
                voucher=str(r["voucher"] or ""),
                received_cents=int(r["received_cents"]),
                paid_cents=int(r["paid_cents"]),
                note=str(r["note"] or ""),
            )
            for r in rows
        ]

    def add_entry(self, entry: ReserveEntry) -> int:
        cur = self._c.execute(
            "INSERT INTO reserve_entries(date, description, category, counterparty, voucher, received_cents, paid_cents, note) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry.date,
                entry.description,
                entry.category,
                entry.counterparty,
                entry.voucher,
                entry.received_cents,
                entry.paid_cents,
                entry.note,
            ),
        )
        return int(cur.lastrowid)


class SQLiteUnitOfWork:
    def __init__(self, db_path: Path | str, timeout_seconds: int = 30) -> None:
        self._db_path = db_path
        self._timeout = timeout_seconds
        self.conn: sqlite3.Connection | None = None
        self.settlements: SQLiteSettlementRepo
        self.cash: SQLiteCashReadRepo
        self.custody: SQLiteCustodyRepo
        self.reserve: SQLiteReserveRepo

    def __enter__(self) -> "SQLiteUnitOfWork":
        self.conn = open_sqlite(self._db_path, self._timeout)
        self.settlements = SQLiteSettlementRepo(self.conn)
        self.cash = SQLiteCashReadRepo(self.conn)
        self.custody = SQLiteCustodyRepo(self.conn)
        self.reserve = SQLiteReserveRepo(self.conn)
        return self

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
