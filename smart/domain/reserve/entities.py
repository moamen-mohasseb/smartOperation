"""Reserve vault domain entities."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReserveSettings:
    opening_cents: int
    opening_date: str


@dataclass(frozen=True)
class ReserveEntry:
    id: int | None
    date: str
    description: str
    category: str
    counterparty: str
    voucher: str
    received_cents: int
    paid_cents: int
    note: str


@dataclass(frozen=True)
class ReserveLedgerSummary:
    settings: ReserveSettings | None
    opening_cents: int
    total_in_cents: int
    total_out_cents: int
    balance_cents: int
    main_balance_cents: int
    rows: list[tuple[ReserveEntry, int]]
