"""Composition Root: wires configuration, infrastructure, and use cases."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from smart.application.allowances.use_cases import (
    GrantAdvanceUseCase,
    RecordAdvanceExpenseUseCase,
    RecordPooledExpenseUseCase,
    ReturnAdvanceCashUseCase,
    ReviewSpendingUseCase,
)
from smart.application.cash.use_cases import (
    AddLineItemUseCase,
    DeleteCashEntryUseCase,
    DeleteLineItemUseCase,
    SaveCashEntryUseCase,
    UpdateOpeningBalanceUseCase,
)
from smart.application.ports.clock import Clock, SystemClock
from smart.application.ports.uow import UnitOfWork
from smart.application.requests.use_cases import (
    DecideAdvanceRequestUseCase,
    HandleReviewActionUseCase,
    SubmitAdvanceRequestUseCase,
    SubmitReviewRequestUseCase,
)
from smart.application.reserve.use_cases import (
    AddReserveEntryUseCase,
    GetReserveSummaryUseCase,
    ListReserveEntriesUseCase,
    SetReserveOpeningUseCase,
)
from smart.application.settlements.use_cases import (
    CloseSettlementUseCase,
    DeleteSettlementUseCase,
    SetPeriodBaseUseCase,
    UpdateSpendingDateUseCase,
)
from smart.infrastructure.db.cash_ops_repos import SQLiteCashOpsUoW
from smart.infrastructure.db.sqlite_uow import SQLiteUnitOfWork


@dataclass(frozen=True)
class AppContainer:
    db_path: Path
    clock: Clock
    uow_factory: Callable[[], UnitOfWork]
    ops_uow_factory: Callable[[], SQLiteCashOpsUoW]
    immediate_ops_uow_factory: Callable[[], SQLiteCashOpsUoW]
    # Settlements
    set_period_base: SetPeriodBaseUseCase
    close_settlement: CloseSettlementUseCase
    delete_settlement: DeleteSettlementUseCase
    update_spending_date: UpdateSpendingDateUseCase
    # Reserve
    get_reserve_summary: GetReserveSummaryUseCase
    set_reserve_opening: SetReserveOpeningUseCase
    add_reserve_entry: AddReserveEntryUseCase
    list_reserve_entries: ListReserveEntriesUseCase
    # Cash
    update_opening_balance: UpdateOpeningBalanceUseCase
    save_cash_entry: SaveCashEntryUseCase
    delete_cash_entry: DeleteCashEntryUseCase
    add_line_item: AddLineItemUseCase
    delete_line_item: DeleteLineItemUseCase
    # Allowances
    grant_advance: GrantAdvanceUseCase
    record_pooled_expense: RecordPooledExpenseUseCase
    record_advance_expense: RecordAdvanceExpenseUseCase
    review_spending: ReviewSpendingUseCase
    return_advance_cash: ReturnAdvanceCashUseCase
    # Requests
    submit_advance_request: SubmitAdvanceRequestUseCase
    submit_review_request: SubmitReviewRequestUseCase
    decide_advance_request: DecideAdvanceRequestUseCase
    handle_review_action: HandleReviewActionUseCase


def build_container(
    db_path: Path | str,
    *,
    clock: Clock | None = None,
    timeout_seconds: int = 30,
) -> AppContainer:
    resolved_db = Path(db_path)
    resolved_clock = clock or SystemClock()

    def uow_factory() -> UnitOfWork:
        return SQLiteUnitOfWork(resolved_db, timeout_seconds=timeout_seconds)

    def ops_uow_factory() -> SQLiteCashOpsUoW:
        return SQLiteCashOpsUoW(resolved_db, timeout_seconds=timeout_seconds, immediate=False)

    def immediate_ops_uow_factory() -> SQLiteCashOpsUoW:
        return SQLiteCashOpsUoW(resolved_db, timeout_seconds=timeout_seconds, immediate=True)

    return AppContainer(
        db_path=resolved_db,
        clock=resolved_clock,
        uow_factory=uow_factory,
        ops_uow_factory=ops_uow_factory,
        immediate_ops_uow_factory=immediate_ops_uow_factory,
        set_period_base=SetPeriodBaseUseCase(uow_factory),
        close_settlement=CloseSettlementUseCase(uow_factory, resolved_clock),
        delete_settlement=DeleteSettlementUseCase(uow_factory),
        update_spending_date=UpdateSpendingDateUseCase(uow_factory, resolved_clock),
        get_reserve_summary=GetReserveSummaryUseCase(uow_factory, resolved_clock),
        set_reserve_opening=SetReserveOpeningUseCase(uow_factory),
        add_reserve_entry=AddReserveEntryUseCase(uow_factory),
        list_reserve_entries=ListReserveEntriesUseCase(uow_factory),
        update_opening_balance=UpdateOpeningBalanceUseCase(ops_uow_factory),
        save_cash_entry=SaveCashEntryUseCase(ops_uow_factory),
        delete_cash_entry=DeleteCashEntryUseCase(ops_uow_factory),
        add_line_item=AddLineItemUseCase(ops_uow_factory),
        delete_line_item=DeleteLineItemUseCase(ops_uow_factory),
        grant_advance=GrantAdvanceUseCase(immediate_ops_uow_factory),
        record_pooled_expense=RecordPooledExpenseUseCase(immediate_ops_uow_factory),
        record_advance_expense=RecordAdvanceExpenseUseCase(immediate_ops_uow_factory),
        review_spending=ReviewSpendingUseCase(immediate_ops_uow_factory),
        return_advance_cash=ReturnAdvanceCashUseCase(immediate_ops_uow_factory),
        submit_advance_request=SubmitAdvanceRequestUseCase(ops_uow_factory),
        submit_review_request=SubmitReviewRequestUseCase(ops_uow_factory),
        decide_advance_request=DecideAdvanceRequestUseCase(immediate_ops_uow_factory, resolved_clock),
        handle_review_action=HandleReviewActionUseCase(immediate_ops_uow_factory),
    )
