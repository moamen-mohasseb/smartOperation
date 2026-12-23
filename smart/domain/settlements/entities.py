"""Settlement domain entities (framework-agnostic dataclasses)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PeriodBase:
    start_date: str
    opening: float
    first_month_id: int
    note: str = ""


@dataclass(frozen=True)
class SettlementMarker:
    id: int | None
    settle_date: str
    cash_entry_id: int | None
    label_year: int
    label_month: int
    note: str = ""
    created_by: str = ""
    period_start: str | None = None
    opening: float | None = None
    cash_in: float | None = None
    manager_out: float | None = None
    custody_out: float | None = None
    closing: float | None = None


@dataclass(frozen=True)
class CashTotals:
    cash_in: float
    cash_out: float
    custody_out: float
    manager_out: float


@dataclass(frozen=True)
class PeriodSnapshot:
    marker_id: int
    settle_date: str
    period_start: str
    opening: float
    cash_in: float
    manager_out: float
    custody_out: float
    closing: float


@dataclass(frozen=True)
class EmployeeBalance:
    name: str
    handed: int
    spent: int
    returned: int
    remaining: int
