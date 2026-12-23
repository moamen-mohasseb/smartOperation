"""Pure settlement business rules (zero Flask/SQLite imports)."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Mapping, Sequence

from smart.domain.errors import ConflictError, PendingExpensesError, ValidationError
from smart.domain.settlements.entities import CashTotals, PeriodBase, PeriodSnapshot, SettlementMarker
from smart.domain.text import norm_name

SPENDING_STATUSES = ("pending", "approved", "rejected")
GROUP_KEY_FIELDS = ("spend_date", "employee", "payee", "category", "description", "invoice", "status")


def parse_iso_date(value: str | None) -> str | None:
    try:
        return date.fromisoformat((value or "").strip()).isoformat()
    except ValueError:
        return None


def day_after(iso_day: str) -> str:
    return (date.fromisoformat(iso_day) + timedelta(days=1)).isoformat()


def day_before(iso_day: str) -> str:
    return (date.fromisoformat(iso_day) - timedelta(days=1)).isoformat()


def calculate_cash_totals(entries: Sequence[Mapping[str, Any]], linked_entry_ids: set[int]) -> CashTotals:
    cash_in = sum(float(e["cash_in"] or 0) for e in entries)
    cash_out = sum(float(e["cash_out"] or 0) for e in entries)
    custody = sum(
        float(e["cash_out"] or 0)
        for e in entries
        if e["id"] in linked_entry_ids or e["category"] == "عهدة"
    )
    return CashTotals(
        cash_in=round(cash_in, 2),
        cash_out=round(cash_out, 2),
        custody_out=round(custody, 2),
        manager_out=round(cash_out - custody, 2),
    )


def compute_snapshots(
    base: PeriodBase,
    markers: Sequence[SettlementMarker],
    totals_by_marker_id: Mapping[int, CashTotals],
    *,
    only_missing: bool = False,
    from_date: str | None = None,
) -> list[PeriodSnapshot]:
    """Compute opening/closing carry-forward snapshots for settlement markers."""
    opening = round(float(base.opening or 0), 2)
    prev_date: str | None = None
    updates: list[PeriodSnapshot] = []

    for marker in markers:
        if marker.id is None:
            continue
        totals = totals_by_marker_id[marker.id]
        need_update = (
            marker.closing is None
            if only_missing
            else (from_date is None or marker.settle_date >= from_date)
        )
        if need_update:
            closing = round(opening + totals.cash_in - totals.cash_out, 2)
            updates.append(
                PeriodSnapshot(
                    marker_id=marker.id,
                    settle_date=marker.settle_date,
                    period_start=day_after(prev_date) if prev_date else base.start_date,
                    opening=opening,
                    cash_in=totals.cash_in,
                    manager_out=totals.manager_out,
                    custody_out=totals.custody_out,
                    closing=closing,
                )
            )
        else:
            closing = (
                round(opening + totals.cash_in - totals.cash_out, 2)
                if marker.closing is None
                else float(marker.closing)
            )
        opening = closing
        prev_date = marker.settle_date

    return updates


def merge_employee_balances(
    names: Mapping[int, str],
    handed: Mapping[int, int],
    spent: Mapping[int, int],
    returned: Mapping[int, int],
) -> list[dict[str, Any]]:
    """Aggregate advances, spending, and returns per normalized employee name.

    Includes employees who appear in spending or returns even if their advance
    predates or sits outside the handed map.
    """
    merged: dict[str, dict[str, Any]] = {}
    all_emp_ids = set(handed.keys()) | set(spent.keys()) | set(returned.keys())
    for emp_id in all_emp_ids:
        display_name = names.get(emp_id, "—")
        key = norm_name(display_name)
        row = merged.setdefault(
            key, {"name": display_name, "handed": 0, "spent": 0, "returned": 0}
        )
        row["handed"] += int(handed.get(emp_id, 0) or 0)
        row["spent"] += int(spent.get(emp_id, 0) or 0)
        row["returned"] += int(returned.get(emp_id, 0) or 0)

    out = sorted(merged.values(), key=lambda r: r["name"])
    for row in out:
        row["remaining"] = row["handed"] - row["spent"] - row["returned"]
    return out


def group_spending(spending_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Merge split parts of the same real expense across multiple advances.

    Preserves `id` (first part id), `ids` (all part ids), and `parts` (amounts)
    so UI templates and bulk date-update actions stay consistent.
    """
    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in spending_rows:
        key = tuple(norm_name(str(row[field] or "")) for field in GROUP_KEY_FIELDS)
        item = groups.get(key)
        row_id = row["id"] if "id" in row.keys() else None
        if item is None:
            item = {
                "id": row_id,
                "ids": [],
                "spend_date": row["spend_date"],
                "employee": row["employee"],
                "payee": row["payee"],
                "category": row["category"],
                "description": row["description"],
                "invoice": row["invoice"],
                "status": row["status"],
                "amount_cents": 0,
                "parts": [],
            }
            groups[key] = item
        if row_id is not None:
            item["ids"].append(row_id)
        item["amount_cents"] += int(row["amount_cents"])
        item["parts"].append(int(row["amount_cents"]))
    return list(groups.values())


def validate_new_settlement(
    *,
    base_start: str,
    settle_date: str | None,
    today: str,
    label_year: int,
    label_month: int,
    label_display: str,
    date_exists: bool,
    label_exists: bool,
    last_closed_date: str | None,
    pending_count: int,
    confirm_pending: bool,
    must_follow_last: bool = False,
) -> None:
    if not settle_date:
        raise ValidationError("تاريخ التسوية غير صالح.")
    if settle_date > today:
        raise ValidationError("لا يمكن تحديد تسوية بتاريخ مستقبلي.")
    if settle_date < base_start:
        raise ValidationError(f"تاريخ التسوية قبل بداية الكشف ({base_start}).")
    if not (2000 <= label_year <= 2100 and 1 <= label_month <= 12):
        raise ValidationError("شهر التسوية غير صالح.")
    if date_exists:
        raise ConflictError("توجد تسوية مسجلة بنفس التاريخ.")
    if label_exists:
        raise ConflictError(f"توجد تسوية مسجلة بالفعل باسم {label_display}؛ اختر شهرًا آخر.")
    if must_follow_last and last_closed_date and settle_date <= last_closed_date:
        raise ConflictError(f"تاريخ التسوية الجديدة يجب أن يكون بعد آخر تسوية ({last_closed_date}).")
    if pending_count > 0 and not confirm_pending:
        raise PendingExpensesError(pending_count)
