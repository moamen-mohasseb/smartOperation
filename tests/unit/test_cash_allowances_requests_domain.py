from __future__ import annotations

from datetime import date

import pytest

from smart.domain.allowances.rules import (
    split_expense_across_advances,
    summarize_advance,
    validate_advance_return,
    validate_review_decision,
    validate_single_advance_expense,
)
from smart.domain.cash.rules import (
    compute_ledger,
    is_date_outside_period,
    month_bounds,
    preserve_non_date_warnings,
    validate_cash_entry_input,
)
from smart.domain.errors import ConflictError, ValidationError
from smart.domain.requests.rules import (
    validate_advance_request_purpose,
    validate_request_decision,
    validate_review_action,
    validate_review_target_selection,
)


def test_validate_cash_entry_and_warnings():
    entry = validate_cash_entry_input(
        month_year=2026,
        month_number=11,
        entry_date="2026-11-10",
        description="شراء أوراق",
        category="مستلزمات مكتبية",
        raw_cash_in=0,
        raw_cash_out=150.5,
    )
    assert entry.cash_out == 150.5
    assert entry.warning == ""
    assert is_date_outside_period(date(2026, 8, 1), 2026, 11) is True
    assert preserve_non_date_warnings("التاريخ خارج الفترة المحاسبية المختارة؛ تفصيل البنود لا يساوي المنصرف", "") == (
        "تفصيل البنود لا يساوي المنصرف"
    )
    assert month_bounds(2026, 12) == ("2026-12-01", "2027-01-01")

    with pytest.raises(ValidationError):
        validate_cash_entry_input(
            month_year=2026,
            month_number=11,
            entry_date="2026-11-10",
            description="خطأ",
            category="",
            raw_cash_in=10,
            raw_cash_out=20,
        )

    # Zero-amount entry is rejected on creation by default, but allowed when editing (allow_zero=True)
    with pytest.raises(ValidationError):
        validate_cash_entry_input(
            month_year=2026,
            month_number=11,
            entry_date="2026-11-10",
            description="صفر جديد",
            category="مصروفات أخرى",
            raw_cash_in=0,
            raw_cash_out=0,
        )

    zero_edited = validate_cash_entry_input(
        month_year=2026,
        month_number=11,
        entry_date="2026-11-10",
        description="تصفير حركة",
        category="مصروفات أخرى",
        raw_cash_in=0,
        raw_cash_out=0,
        allow_zero=True,
    )
    assert zero_edited.cash_in == 0.0
    assert zero_edited.cash_out == 0.0


def test_compute_ledger_running_balance():
    rows, total_in, total_out, closing = compute_ledger(
        1000.0,
        [{"id": 1, "cash_in": 500.0, "cash_out": 0.0}, {"id": 2, "cash_in": 0.0, "cash_out": 200.25}],
    )
    assert rows[0]["balance"] == 1500.0
    assert rows[1]["balance"] == 1299.75
    assert (total_in, total_out, closing) == (500.0, 200.25, 1299.75)


def test_split_expense_across_advances_fifo():
    advs = [{"id": 1, "remaining": 28350}, {"id": 2, "remaining": 50000}]
    assert split_expense_across_advances(40000, advs) == [(1, 28350), (2, 11650)]
    with pytest.raises(ConflictError):
        split_expense_across_advances(90000, advs)
    assert summarize_advance(10000, 3000, 2000) == (5000, 3000, 2000)
    with pytest.raises(ConflictError):
        validate_single_advance_expense(500, 400)
    with pytest.raises(ConflictError):
        validate_advance_return(500, 400)
    assert validate_review_decision("approved", "pending") == "approved"
    with pytest.raises(ConflictError):
        validate_review_decision("rejected", "approved")


def test_requests_domain_rules():
    assert validate_advance_request_purpose("  مستلزمات  ") == "مستلزمات"
    with pytest.raises(ValidationError):
        validate_advance_request_purpose("   ")
    assert validate_review_target_selection("5", "") == ("cash", 5)
    assert validate_review_target_selection("", "7") == ("spending", 7)
    with pytest.raises(ValidationError):
        validate_review_target_selection("5", "7")
    assert validate_request_decision("approved", "pending") == "approved"
    with pytest.raises(ConflictError):
        validate_request_decision("rejected", "rejected")
    with pytest.raises(ValidationError):
        validate_review_action("cancel", "", "pending")
    assert validate_review_action("cancel", "خطأ إدخال", "pending") == ("cancel", "خطأ إدخال")
