from __future__ import annotations

import pytest

from smart.domain.errors import ConflictError, ValidationError
from smart.domain.reserve.entities import ReserveEntry, ReserveSettings
from smart.domain.reserve.rules import (
    build_reserve_summary,
    parse_reserve_entry,
    parse_reserve_opening,
)


def test_parse_reserve_opening_blocks_override_after_entries():
    with pytest.raises(ConflictError):
        parse_reserve_opening(
            "100",
            "2026-12-01",
            has_existing_entries=True,
            has_existing_settings=True,
        )
    s = parse_reserve_opening(
        "2500.50",
        "2026-12-01",
        has_existing_entries=False,
        has_existing_settings=False,
    )
    assert s == ReserveSettings(opening_cents=250050, opening_date="2026-12-01")


def test_parse_reserve_entry_requires_exactly_one_side():
    with pytest.raises(ValidationError):
        parse_reserve_entry(
            raw_date="2026-12-02",
            description="اختبار",
            raw_received="100",
            raw_paid="50",
        )
    with pytest.raises(ValidationError):
        parse_reserve_entry(
            raw_date="2026-12-02",
            description="اختبار",
            raw_received="0",
            raw_paid="0",
        )
    entry = parse_reserve_entry(
        raw_date="2026-12-02",
        description="تمويل",
        raw_received="300",
        raw_paid="0",
    )
    assert entry.received_cents == 30000
    assert entry.paid_cents == 0


def test_build_reserve_summary_running_balance():
    settings = ReserveSettings(opening_cents=100000, opening_date="2026-12-01")
    entries = [
        ReserveEntry(1, "2026-12-02", "وارد", "", "", "", 50000, 0, ""),
        ReserveEntry(2, "2026-12-03", "منصرف", "", "", "", 0, 20000, ""),
    ]
    summary = build_reserve_summary(settings, entries, main_balance_cents=77700)
    assert summary.total_in_cents == 50000
    assert summary.total_out_cents == 20000
    assert summary.balance_cents == 130000
    assert summary.main_balance_cents == 77700
    assert summary.rows[0][1] == 150000
    assert summary.rows[1][1] == 130000
