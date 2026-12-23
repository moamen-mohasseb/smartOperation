"""Employee advances (عهد الموظفين) application use cases."""
from __future__ import annotations

from datetime import date
from typing import Any, Callable

from smart.domain.allowances.rules import (
    split_expense_across_advances,
    validate_advance_return,
    validate_review_decision,
    validate_single_advance_expense,
)
from smart.domain.auth.entities import Actor
from smart.domain.errors import NotFoundError, PermissionDeniedError, ValidationError
from smart.domain.money import Money


def _parse_positive_cents(raw_amount: object) -> int:
    return Money.from_decimal_input(
        raw_amount,
        allow_negative=False,
        allow_zero=False,
        error_message="المبلغ يجب أن يكون رقمًا موجبًا",
    ).cents


def _parse_iso_day(raw_date: str | None) -> date:
    try:
        return date.fromisoformat(str(raw_date or "").strip())
    except ValueError as exc:
        raise ValidationError("التاريخ غير صالح.") from exc


class GrantAdvanceUseCase:
    def __init__(self, immediate_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = immediate_uow_factory

    def execute(
        self,
        actor: Actor,
        *,
        employee_id: int,
        raw_amount: object,
        raw_paid_date: str | None,
        voucher: str = "",
        note: str = "",
    ) -> int:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        amount_cents = _parse_positive_cents(raw_amount)
        paid_day = _parse_iso_day(raw_paid_date)
        with self._uow_factory() as uow:
            employee = uow.allowances.get_active_employee(employee_id)
            if employee is None:
                raise ValidationError("الموظف غير موجود أو موقوف.")
            month = uow.cash_write.get_or_create_month(paid_day.year, paid_day.month, create=True)
            cash_entry_id = uow.cash_write.insert_entry(
                int(month["id"]),
                {
                    "entry_date": paid_day.isoformat(),
                    "voucher": voucher,
                    "description": f"تسليم عهدة للموظف {employee['name']}",
                    "category": "عهدة",
                    "cash_in": 0.0,
                    "cash_out": amount_cents / 100,
                    "warning": "",
                    "note": note,
                    "cash_source": "",
                    "payee": str(employee["name"]),
                    "payment_method": "",
                    "invoice_no": "",
                },
            )
            adv_id = uow.allowances.create_advance(
                employee_id, amount_cents, paid_day.isoformat(), cash_entry_id, voucher, note
            )
            uow.commit()
            return adv_id


class RecordPooledExpenseUseCase:
    """Records a single expense split FIFO across the employee's active advances."""

    def __init__(self, immediate_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = immediate_uow_factory

    def execute(
        self,
        *,
        employee_id: int,
        raw_amount: object,
        raw_spend_date: str | None,
        payee: str,
        category: str,
        description: str,
        invoice: str = "",
        note: str = "",
    ) -> list[tuple[int, int]]:
        amount_cents = _parse_positive_cents(raw_amount)
        spend_day = _parse_iso_day(raw_spend_date)
        p = str(payee or "").strip()
        cat = str(category or "").strip()
        desc = str(description or "").strip()
        if not all((p, cat, desc)):
            raise ValidationError("المستلم والتصنيف والبيان حقول مطلوبة.")

        with self._uow_factory() as uow:
            advances = uow.allowances.employee_advances_ordered(employee_id)
            parts = split_expense_across_advances(amount_cents, advances)
            split_note = (
                f"جزء من مصروف إجماليه {Money(amount_cents).format()} جنيه" if len(parts) > 1 else ""
            )
            combined_note = " - ".join(x for x in (note, split_note) if x)
            for adv_id, part_cents in parts:
                uow.allowances.add_spending(
                    adv_id, spend_day.isoformat(), p, cat, desc, invoice, part_cents, combined_note
                )
            uow.commit()
            return parts


class RecordAdvanceExpenseUseCase:
    def __init__(self, immediate_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = immediate_uow_factory

    def execute(
        self,
        actor: Actor,
        *,
        advance_id: int,
        staff_employee_id: int | None,
        raw_amount: object,
        raw_spend_date: str | None,
        payee: str,
        category: str,
        description: str,
        invoice: str = "",
        note: str = "",
    ) -> int:
        amount_cents = _parse_positive_cents(raw_amount)
        spend_day = _parse_iso_day(raw_spend_date)
        p = str(payee or "").strip()
        cat = str(category or "").strip()
        desc = str(description or "").strip()
        if not all((p, cat, desc)):
            raise ValidationError("المستلم والتصنيف والبيان حقول مطلوبة.")

        with self._uow_factory() as uow:
            adv = uow.allowances.get_advance(advance_id)
            if adv is None:
                raise NotFoundError("العهدة غير موجودة.")
            if not actor.is_manager_like and staff_employee_id != int(adv["employee_id"]):
                raise PermissionDeniedError()
            totals = uow.allowances.advance_totals(advance_id)
            assert totals is not None
            amt, spent, returned = totals
            validate_single_advance_expense(amount_cents, amt - spent - returned)
            spend_id = uow.allowances.add_spending(
                advance_id, spend_day.isoformat(), p, cat, desc, invoice, amount_cents, note
            )
            uow.commit()
            return spend_id


class ReviewSpendingUseCase:
    def __init__(self, immediate_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = immediate_uow_factory

    def execute(self, actor: Actor, spend_id: int, decision: str) -> int:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        with self._uow_factory() as uow:
            row = uow.allowances.get_spending(spend_id)
            if row is None:
                raise NotFoundError("المصروف غير موجود.")
            valid_decision = validate_review_decision(decision, str(row["status"]))
            uow.allowances.update_spending_status(spend_id, valid_decision)
            uow.commit()
            return int(row["advance_id"])


class ReturnAdvanceCashUseCase:
    def __init__(self, immediate_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = immediate_uow_factory

    def execute(
        self,
        actor: Actor,
        *,
        advance_id: int,
        raw_amount: object,
        raw_return_date: str | None,
        note: str = "",
    ) -> int:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        amount_cents = _parse_positive_cents(raw_amount)
        return_day = _parse_iso_day(raw_return_date)
        with self._uow_factory() as uow:
            adv = uow.allowances.get_advance(advance_id)
            if adv is None:
                raise NotFoundError("العهدة غير موجودة.")
            totals = uow.allowances.advance_totals(advance_id)
            assert totals is not None
            amt, spent, returned = totals
            validate_advance_return(amount_cents, amt - spent - returned)
            month = uow.cash_write.get_or_create_month(return_day.year, return_day.month, create=True)
            cash_entry_id = uow.cash_write.insert_entry(
                int(month["id"]),
                {
                    "entry_date": return_day.isoformat(),
                    "voucher": "",
                    "description": f"استرداد عهدة من {adv['name']}",
                    "category": "مرتجع عهدة",
                    "cash_in": amount_cents / 100,
                    "cash_out": 0.0,
                    "warning": "",
                    "note": note,
                    "cash_source": str(adv["name"]),
                    "payee": "",
                    "payment_method": "",
                    "invoice_no": "",
                },
            )
            ret_id = uow.allowances.add_return(
                advance_id, amount_cents, return_day.isoformat(), cash_entry_id, note
            )
            uow.commit()
            return ret_id
