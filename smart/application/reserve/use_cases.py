"""Reserve vault application use cases."""
from __future__ import annotations

from typing import Callable

from smart.application.ports.clock import Clock
from smart.application.ports.uow import UnitOfWork
from smart.application.settlements.use_cases import build_period_chain
from smart.domain.auth.entities import Actor
from smart.domain.errors import PermissionDeniedError
from smart.domain.reserve.entities import ReserveEntry, ReserveLedgerSummary
from smart.domain.reserve.rules import (
    build_reserve_summary,
    parse_reserve_entry,
    parse_reserve_opening,
)


def compute_main_treasury_balance_cents(uow: UnitOfWork, clock: Clock) -> int:
    """Main treasury current balance = closing balance of current settlement period.

    Falls back to the latest saved cash month ONLY when the settlement statement
    base is not configured (never swallows unexpected errors silently).
    """
    chain = build_period_chain(uow, clock)
    if chain:
        return round(float(chain[-1]["closing"]) * 100)
    return uow.cash.latest_month_balance_cents()


class GetReserveSummaryUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    def execute(self, actor: Actor) -> ReserveLedgerSummary:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        with self._uow_factory() as uow:
            settings = uow.reserve.get_settings()
            entries = uow.reserve.list_entries()
            main_cents = compute_main_treasury_balance_cents(uow, self._clock)
            return build_reserve_summary(settings, entries, main_cents)


class SetReserveOpeningUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def execute(self, actor: Actor, raw_amount: object, raw_date: str | None) -> None:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        with self._uow_factory() as uow:
            settings = parse_reserve_opening(
                raw_amount,
                raw_date,
                has_existing_entries=uow.reserve.count_entries() > 0,
                has_existing_settings=uow.reserve.get_settings() is not None,
            )
            uow.reserve.save_settings(settings)
            uow.commit()


class AddReserveEntryUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def execute(
        self,
        actor: Actor,
        *,
        raw_date: str | None,
        description: str | None,
        raw_received: object,
        raw_paid: object,
        category: str = "",
        counterparty: str = "",
        voucher: str = "",
        note: str = "",
    ) -> int:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        entry = parse_reserve_entry(
            raw_date=raw_date,
            description=description,
            raw_received=raw_received,
            raw_paid=raw_paid,
            category=category,
            counterparty=counterparty,
            voucher=voucher,
            note=note,
        )
        with self._uow_factory() as uow:
            entry_id = uow.reserve.add_entry(entry)
            uow.commit()
            return entry_id


class ListReserveEntriesUseCase:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    def execute(self, actor: Actor) -> list[ReserveEntry]:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        with self._uow_factory() as uow:
            return uow.reserve.list_entries()
