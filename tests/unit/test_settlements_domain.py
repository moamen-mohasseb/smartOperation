from __future__ import annotations

import pytest

from smart.domain.errors import ConflictError, PendingExpensesError, ValidationError
from smart.domain.settlements.entities import CashTotals, PeriodBase, SettlementMarker
from smart.domain.settlements.rules import (
    calculate_cash_totals,
    compute_snapshots,
    group_spending,
    merge_employee_balances,
    validate_new_settlement,
)


def test_group_spending_merges_split_expenses_and_preserves_ids():
    rows = [
        {
            "id": 10,
            "spend_date": "2026-11-05",
            "employee": "أحمد علي",
            "payee": "محطة بنزين",
            "category": "بنزين وزيوت",
            "description": "بنزين سيارة",
            "invoice": "100",
            "status": "approved",
            "amount_cents": 28350,
        },
        {
            "id": 11,
            "spend_date": "2026-11-05",
            "employee": "احمد علي",  # normalized match
            "payee": "محطة بنزين",
            "category": "بنزين وزيوت",
            "description": "بنزين سيارة",
            "invoice": "100",
            "status": "approved",
            "amount_cents": 11650,
        },
    ]
    grouped = group_spending(rows)
    assert len(grouped) == 1
    assert grouped[0]["amount_cents"] == 40000
    assert grouped[0]["id"] == 10
    assert grouped[0]["ids"] == [10, 11]
    assert grouped[0]["parts"] == [28350, 11650]


def test_merge_employee_balances_includes_employees_without_handed():
    names = {1: "صباح مسعود", 2: "محمد سعيد"}
    handed = {1: 100000}
    spent = {1: 40000, 2: 20000}
    returned = {2: 5000}
    balances = merge_employee_balances(names, handed, spent, returned)
    by_name = {b["name"]: b for b in balances}
    assert by_name["صباح مسعود"]["remaining"] == 60000
    assert by_name["محمد سعيد"]["remaining"] == -25000


def test_calculate_cash_totals_splits_custody_and_manager():
    entries = [
        {"id": 1, "cash_in": 5000.0, "cash_out": 0.0, "category": "وارد نقدي"},
        {"id": 2, "cash_in": 0.0, "cash_out": 1200.0, "category": "عهدة"},
        {"id": 3, "cash_in": 0.0, "cash_out": 300.0, "category": "بوفيه"},
        {"id": 4, "cash_in": 0.0, "cash_out": 500.0, "category": "صيانة"},
    ]
    totals = calculate_cash_totals(entries, linked_entry_ids={4})
    assert totals.cash_in == 5000.0
    assert totals.cash_out == 2000.0
    assert totals.custody_out == 1700.0
    assert totals.manager_out == 300.0


def test_compute_snapshots_carries_forward_closing_balance():
    base = PeriodBase(start_date="2026-10-25", opening=1000.0, first_month_id=1)
    markers = [
        SettlementMarker(id=1, settle_date="2026-11-10", cash_entry_id=None, label_year=2026, label_month=11),
        SettlementMarker(id=2, settle_date="2026-12-10", cash_entry_id=None, label_year=2026, label_month=12),
    ]
    totals_map = {
        1: CashTotals(cash_in=500.0, cash_out=200.0, custody_out=100.0, manager_out=100.0),
        2: CashTotals(cash_in=300.0, cash_out=600.0, custody_out=0.0, manager_out=600.0),
    }
    snaps = compute_snapshots(base, markers, totals_map)
    assert snaps[0].opening == 1000.0
    assert snaps[0].closing == 1300.0
    assert snaps[1].period_start == "2026-11-11"
    assert snaps[1].opening == 1300.0
    assert snaps[1].closing == 1000.0


def test_validate_new_settlement_errors():
    common = dict(
        base_start="2026-10-25",
        settle_date="2026-11-30",
        today="2026-12-20",
        label_year=2026,
        label_month=11,
        label_display="نوفمبر 2026",
        date_exists=False,
        label_exists=False,
        last_closed_date=None,
        pending_count=0,
        confirm_pending=False,
        must_follow_last=True,
    )
    validate_new_settlement(**common)

    with pytest.raises(ValidationError):
        validate_new_settlement(**{**common, "settle_date": "2026-12-25"})
    with pytest.raises(ValidationError):
        validate_new_settlement(**{**common, "settle_date": "2026-10-01"})
    with pytest.raises(ConflictError):
        validate_new_settlement(**{**common, "date_exists": True})
    with pytest.raises(ConflictError):
        validate_new_settlement(**{**common, "last_closed_date": "2026-12-01"})
    with pytest.raises(PendingExpensesError):
        validate_new_settlement(**{**common, "pending_count": 3, "confirm_pending": False})
    validate_new_settlement(**{**common, "pending_count": 3, "confirm_pending": True})
