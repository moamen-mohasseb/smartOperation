from __future__ import annotations

from datetime import date

import pytest

from smart.application.settlements.use_cases import (
    CloseSettlementCommand,
    CloseSettlementUseCase,
    UpdateSpendingDateUseCase,
)
from smart.domain.auth.entities import Actor
from smart.domain.errors import PendingExpensesError, PermissionDeniedError
from smart.domain.settlements.entities import PeriodBase, PeriodSnapshot, SettlementMarker


class FixedClock:
    def today(self) -> date:
        return date(2026, 12, 20)


class FakeSettlementRepo:
    def __init__(self, base: PeriodBase | None):
        self.base = base
        self.markers: list[SettlementMarker] = []
        self._next_id = 1

    def get_base(self):
        return self.base

    def save_base(self, base):
        self.base = base

    def list_markers(self):
        return sorted(self.markers, key=lambda m: (m.settle_date, m.id or 0))

    def get_marker(self, marker_id):
        return next((m for m in self.markers if m.id == marker_id), None)

    def exists_for_date(self, settle_date):
        return any(m.settle_date == settle_date for m in self.markers)

    def exists_for_label(self, year, month):
        return any(m.label_year == year and m.label_month == month for m in self.markers)

    def last_date_before(self, settle_date):
        prev = [m.settle_date for m in self.markers if m.settle_date < settle_date]
        return max(prev) if prev else None

    def closing_for_date(self, settle_date):
        m = next((x for x in self.markers if x.settle_date == settle_date), None)
        return m.closing if m else None

    def add_marker(self, marker):
        mid = self._next_id
        self._next_id += 1
        self.markers.append(
            SettlementMarker(
                id=mid,
                settle_date=marker.settle_date,
                cash_entry_id=marker.cash_entry_id,
                label_year=marker.label_year,
                label_month=marker.label_month,
                note=marker.note,
                created_by=marker.created_by,
            )
        )
        return mid

    def delete_marker(self, marker_id):
        self.markers = [m for m in self.markers if m.id != marker_id]

    def apply_snapshots(self, snapshots: list[PeriodSnapshot]):
        by_id = {s.marker_id: s for s in snapshots}
        new_markers = []
        for m in self.markers:
            if m.id in by_id:
                s = by_id[m.id]
                new_markers.append(
                    SettlementMarker(
                        id=m.id,
                        settle_date=m.settle_date,
                        cash_entry_id=m.cash_entry_id,
                        label_year=m.label_year,
                        label_month=m.label_month,
                        note=m.note,
                        created_by=m.created_by,
                        period_start=s.period_start,
                        opening=s.opening,
                        cash_in=s.cash_in,
                        manager_out=s.manager_out,
                        custody_out=s.custody_out,
                        closing=s.closing,
                    )
                )
            else:
                new_markers.append(m)
        self.markers = new_markers

    def marked_cash_entry_ids(self):
        return {m.cash_entry_id for m in self.markers if m.cash_entry_id is not None}


class FakeCashRepo:
    def entries_between(self, first_month_id, base_start, prev_end, end):
        return [
            {"id": 1, "cash_in": 400.0, "cash_out": 150.0, "category": "بوفيه"},
        ]

    def month_exists(self, month_id):
        return True

    def get_entry(self, entry_id):
        return None


class FakeCustodyRepo:
    def __init__(self, spending):
        self.spending = spending
        self.updated: tuple[list[int], str] | None = None

    def linked_cash_entry_ids(self):
        return set()

    def spending_between(self, lower, end):
        return self.spending

    def update_spending_dates(self, spend_ids, new_date):
        self.updated = (list(spend_ids), new_date)
        return len(spend_ids)


class FakeUoW:
    def __init__(self, settlements, cash, custody):
        self.settlements = settlements
        self.cash = cash
        self.custody = custody
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


def test_close_settlement_requires_manager_like_and_respects_pending():
    base = PeriodBase(start_date="2026-10-25", opening=1000.0, first_month_id=1)
    uow = FakeUoW(
        FakeSettlementRepo(base),
        FakeCashRepo(),
        FakeCustodyRepo([{"status": "pending"}]),
    )
    uc = CloseSettlementUseCase(lambda: uow, FixedClock())
    cmd = CloseSettlementCommand("2026-11-30", 2026, 11, "test", confirm_pending=False)

    staff = Actor(username="staff", role="staff", staff_settlement_view=True)
    with pytest.raises(PermissionDeniedError):
        uc.execute(staff, cmd)

    mgr = Actor(username="manager", role="manager")
    with pytest.raises(PendingExpensesError):
        uc.execute(mgr, cmd)
    assert not uow.committed

    result = uc.execute(
        mgr, CloseSettlementCommand("2026-11-30", 2026, 11, "ok", confirm_pending=True)
    )
    assert result.marker_id == 1
    assert uow.committed
    assert uow.settlements.list_markers()[0].closing == 1250.0


def test_update_spending_date_manager_only():
    custody = FakeCustodyRepo([])
    uow = FakeUoW(FakeSettlementRepo(None), FakeCashRepo(), custody)
    uc = UpdateSpendingDateUseCase(lambda: uow, FixedClock())

    custom_mgr = Actor(username="ali", role="mills_manager", permissions=frozenset({"settlements_edit"}))
    with pytest.raises(PermissionDeniedError):
        uc.execute(custom_mgr, [1, 2], "2026-12-10")

    mgr = Actor(username="manager", role="manager")
    count = uc.execute(mgr, [2, 1, 2], "2026-12-10")
    assert count == 2
    assert custody.updated == ([1, 2], "2026-12-10")
    assert uow.committed
