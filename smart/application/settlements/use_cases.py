"""Settlements application use cases (framework-agnostic orchestration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from smart.application.ports.clock import Clock
from smart.application.ports.uow import UnitOfWork
from smart.domain.auth.entities import Actor
from smart.domain.errors import NotFoundError, PermissionDeniedError, ValidationError
from smart.domain.settlements.entities import PeriodBase, SettlementMarker
from smart.domain.settlements.rules import (
    SPENDING_STATUSES,
    calculate_cash_totals,
    compute_snapshots,
    day_after,
    day_before,
    group_spending,
    merge_employee_balances,
    parse_iso_date,
    validate_new_settlement,
)

MONTHS_AR = (
    "يناير",
    "فبراير",
    "مارس",
    "أبريل",
    "مايو",
    "يونيو",
    "يوليو",
    "أغسطس",
    "سبتمبر",
    "أكتوبر",
    "نوفمبر",
    "ديسمبر",
)


def label_text(year: int, month: int) -> str:
    return f"{MONTHS_AR[month - 1]} {year}"


def build_staff_report(uow: UnitOfWork, lower: str | None, end: str | None) -> dict[str, Any]:
    advances = uow.custody.advances_between(lower, end)
    spending = uow.custody.spending_between(lower, end)
    returns = uow.custody.returns_between(lower, end)
    totals: dict[str, int] = {
        "handed": sum(int(x["amount_cents"]) for x in advances),
        "returned": sum(int(x["amount_cents"]) for x in returns),
    }
    for status in SPENDING_STATUSES:
        totals[status] = sum(int(x["amount_cents"]) for x in spending if x["status"] == status)
    totals["pending_count"] = sum(1 for x in spending if x["status"] == "pending")
    grouped = group_spending(spending)
    totals["pending_ops"] = sum(1 for x in grouped if x["status"] == "pending")
    names, handed, spent, returned = uow.custody.employee_totals(end)
    balances = merge_employee_balances(names, handed, spent, returned)
    return {
        "advances": advances,
        "spending": spending,
        "spending_grouped": grouped,
        "returns": returns,
        "totals": totals,
        "balances": balances,
    }


def build_period_chain(uow: UnitOfWork, clock: Clock) -> list[dict[str, Any]] | None:
    base = uow.settlements.get_base()
    if base is None:
        return None
    markers = uow.settlements.list_markers()
    linked_ids = uow.custody.linked_cash_entry_ids()
    chain: list[dict[str, Any]] = []
    prev: str | None = None
    opening = base.opening
    floor = day_before(base.start_date)

    for marker in markers:
        entries = uow.cash.entries_between(base.first_month_id, base.start_date, prev, marker.settle_date)
        totals = calculate_cash_totals(entries, linked_ids)
        live_closing = round(opening + totals.cash_in - totals.cash_out, 2)
        saved = marker.closing is not None
        period_opening = marker.opening if saved and marker.opening is not None else opening
        period_in = marker.cash_in if saved and marker.cash_in is not None else totals.cash_in
        period_mgr = marker.manager_out if saved and marker.manager_out is not None else totals.manager_out
        period_cust = marker.custody_out if saved and marker.custody_out is not None else totals.custody_out
        period_closing = marker.closing if saved and marker.closing is not None else live_closing
        period = {
            "id": marker.id,
            "row": marker,
            "closed": True,
            "number": marker.label_month,
            "year": marker.label_year,
            "label": label_text(marker.label_year, marker.label_month),
            "start": day_after(prev) if prev else base.start_date,
            "end": marker.settle_date,
            "lower": prev or floor,
            "opening": period_opening,
            "cash_in": period_in,
            "manager_out": period_mgr,
            "custody_out": period_cust,
            "cash_out": round(period_mgr + period_cust, 2),
            "closing": period_closing,
            "live_closing": live_closing,
            "drift": saved and marker.closing is not None and abs(live_closing - marker.closing) > 0.005,
            "entries": entries,
        }
        chain.append(period)
        opening = period["closing"]
        prev = marker.settle_date

    entries = uow.cash.entries_between(base.first_month_id, base.start_date, prev, None)
    totals = calculate_cash_totals(entries, linked_ids)
    today = clock.today()
    ny, nm = today.year, today.month
    if chain:
        ly, lm = chain[-1]["year"], chain[-1]["number"]
        nxt = (ly + 1, 1) if lm == 12 else (ly, lm + 1)
        ny, nm = max((ny, nm), nxt)
    cur = {
        "id": None,
        "closed": False,
        "number": nm,
        "year": ny,
        "label": label_text(ny, nm),
        "start": day_after(prev) if prev else base.start_date,
        "end": None,
        "lower": prev or floor,
        "opening": opening,
        "cash_in": totals.cash_in,
        "manager_out": totals.manager_out,
        "custody_out": totals.custody_out,
        "cash_out": totals.cash_out,
        "closing": round(opening + totals.cash_in - totals.cash_out, 2),
        "live_closing": None,
        "drift": False,
        "entries": entries,
    }
    chain.append(cur)

    for period in chain:
        staff = build_staff_report(uow, period["lower"], period["end"])
        period["staff"] = staff
        t = staff["totals"]
        period["staff_spent"] = round((t["approved"] + t["pending"]) / 100, 2)
        period["actual_expenses"] = round(period["manager_out"] + period["staff_spent"], 2)
        period["staff_remaining"] = round(sum(b["remaining"] for b in staff["balances"]) / 100, 2)
    return chain


def refresh_all_snapshots(
    uow: UnitOfWork, *, only_missing: bool = False, from_date: str | None = None
) -> None:
    base = uow.settlements.get_base()
    if base is None:
        return
    markers = uow.settlements.list_markers()
    linked_ids = uow.custody.linked_cash_entry_ids()
    totals_by_id = {}
    prev: str | None = None
    for marker in markers:
        entries = uow.cash.entries_between(base.first_month_id, base.start_date, prev, marker.settle_date)
        if marker.id is not None:
            totals_by_id[marker.id] = calculate_cash_totals(entries, linked_ids)
        prev = marker.settle_date
    updates = compute_snapshots(
        base, markers, totals_by_id, only_missing=only_missing, from_date=from_date
    )
    uow.settlements.apply_snapshots(updates)


@dataclass(frozen=True)
class CloseSettlementCommand:
    settle_date: str | None
    label_year: int
    label_month: int
    note: str
    confirm_pending: bool
    cash_entry_id: int | None = None
    must_follow_last: bool = True


@dataclass(frozen=True)
class CloseSettlementResult:
    marker_id: int
    settle_date: str
    label_year: int
    label_month: int


class SetPeriodBaseUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def execute(self, actor: Actor, start_date: str | None, opening: float, first_month_id: int) -> None:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        day = parse_iso_date(start_date)
        if not day or abs(opening) > 1e12:
            raise ValidationError("بيانات بداية الكشف غير صالحة.")
        with self._uow_factory() as uow:
            if not uow.cash.month_exists(first_month_id):
                raise ValidationError("الشهر المرجعي غير موجود.")
            uow.settlements.save_base(
                PeriodBase(start_date=day, opening=round(opening, 2), first_month_id=first_month_id, note="ضبط يدوي")
            )
            refresh_all_snapshots(uow)
            uow.commit()


class CloseSettlementUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    def execute(self, actor: Actor, cmd: CloseSettlementCommand) -> CloseSettlementResult:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        day = parse_iso_date(cmd.settle_date)
        with self._uow_factory() as uow:
            base = uow.settlements.get_base()
            if base is None:
                raise ValidationError("لم يُضبط بدء الكشف بعد.")
            if cmd.cash_entry_id is not None:
                entry = uow.cash.get_entry(cmd.cash_entry_id)
                if not entry or float(entry["cash_out"] or 0) <= 0 or entry["month_id"] < base.first_month_id:
                    raise NotFoundError("مصروف التسوية غير موجود.")
            markers = uow.settlements.list_markers()
            last_closed = markers[-1].settle_date if markers else None
            pending = 0
            if day:
                prev = uow.settlements.last_date_before(day)
                lower = prev or day_before(base.start_date)
                pending = sum(
                    1 for row in uow.custody.spending_between(lower, day) if row["status"] == "pending"
                )
            validate_new_settlement(
                base_start=base.start_date,
                settle_date=day,
                today=self._clock.today().isoformat(),
                label_year=cmd.label_year,
                label_month=cmd.label_month,
                label_display=(
                    label_text(cmd.label_year, cmd.label_month)
                    if 1 <= cmd.label_month <= 12
                    else f"{cmd.label_month}/{cmd.label_year}"
                ),
                date_exists=bool(day and uow.settlements.exists_for_date(day)),
                label_exists=uow.settlements.exists_for_label(cmd.label_year, cmd.label_month),
                last_closed_date=last_closed,
                pending_count=pending,
                confirm_pending=cmd.confirm_pending,
                must_follow_last=cmd.must_follow_last,
            )
            assert day is not None
            marker_id = uow.settlements.add_marker(
                SettlementMarker(
                    id=None,
                    settle_date=day,
                    cash_entry_id=cmd.cash_entry_id,
                    label_year=cmd.label_year,
                    label_month=cmd.label_month,
                    note=cmd.note.strip()[:300],
                    created_by=actor.username,
                )
            )
            refresh_all_snapshots(uow, from_date=day)
            uow.commit()
            return CloseSettlementResult(marker_id, day, cmd.label_year, cmd.label_month)


class DeleteSettlementUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def execute(self, actor: Actor, settlement_id: int) -> None:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        with self._uow_factory() as uow:
            marker = uow.settlements.get_marker(settlement_id)
            if marker is None:
                raise NotFoundError("التسوية غير موجودة.")
            uow.settlements.delete_marker(settlement_id)
            refresh_all_snapshots(uow, from_date=marker.settle_date)
            uow.commit()


class UpdateSpendingDateUseCase:
    """Safely updates the spend_date of a spending expense (including split parts)."""

    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    def execute(self, actor: Actor, spend_ids: list[int], raw_date: str | None) -> int:
        if not actor.is_manager:
            raise PermissionDeniedError("تعديل تاريخ مصروف الموظف متاح للمدير فقط.")
        new_date = parse_iso_date(raw_date)
        if not new_date:
            raise ValidationError("تاريخ المصروف غير صالح.")
        if new_date > self._clock.today().isoformat():
            raise ValidationError("لا يمكن اختيار تاريخ مستقبلي.")
        clean_ids = sorted({int(i) for i in spend_ids if int(i) > 0})
        if not clean_ids:
            raise ValidationError("لم يُحدد مصروف للتحديث.")
        with self._uow_factory() as uow:
            updated = uow.custody.update_spending_dates(clean_ids, new_date)
            if updated == 0:
                raise NotFoundError("المصروف المطلوب غير موجود.")
            uow.commit()
            return updated
