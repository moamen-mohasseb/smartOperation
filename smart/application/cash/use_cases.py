"""Cash ledger application use cases."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Callable

from smart.domain.auth.entities import Actor
from smart.domain.cash.rules import preserve_non_date_warnings, validate_cash_entry_input
from smart.domain.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError


class UpdateOpeningBalanceUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(self, year: int, month: int, raw_opening: object, note: str) -> None:
        try:
            opening = round(float(raw_opening), 2)
        except (ValueError, TypeError) as exc:
            raise ValidationError("الرصيد الافتتاحي غير صالح.") from exc
        if abs(opening) > 1e12:
            raise ValidationError("الرصيد الافتتاحي خارج النطاق المسموح.")
        with self._uow_factory() as uow:
            m = uow.cash_write.get_or_create_month(year, month, create=True)
            uow.cash_write.update_month_opening(int(m["id"]), opening, str(note or ""), float(m["opening"]))
            uow.commit()


class SaveCashEntryUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(
        self,
        *,
        year: int,
        month: int,
        entry_id: int | None = None,
        month_id_override: int | None = None,
        entry_date: str | None,
        description: str | None,
        category: str | None,
        raw_cash_in: object,
        raw_cash_out: object,
        voucher: str = "",
        note: str = "",
        cash_source: str = "",
        payee: str = "",
        payment_method: str = "",
        invoice_no: str = "",
        audit_create_source: str | None = None,
    ) -> int:
        with self._uow_factory() as uow:
            if month_id_override is not None:
                m = uow.cash_write.get_month_by_id(month_id_override)
                if m is None:
                    raise NotFoundError("الشهر المحاسبي غير موجود.")
                my, mm = int(m["year"]), int(m["month"])
            else:
                m = uow.cash_write.get_or_create_month(year, month, create=True)
                my, mm = year, month

            validated = validate_cash_entry_input(
                month_year=my,
                month_number=mm,
                entry_date=entry_date,
                description=description,
                category=category,
                raw_cash_in=raw_cash_in,
                raw_cash_out=raw_cash_out,
                voucher=voucher,
                note=note,
                cash_source=cash_source,
                payee=payee,
                payment_method=payment_method,
                invoice_no=invoice_no,
                allow_zero=entry_id is not None,
            )
            data = asdict(validated)
            if entry_id is None:
                created_id = uow.cash_write.insert_entry(int(m["id"]), data)
                if audit_create_source:
                    uow.cash_write.add_audit(
                        "create",
                        created_id,
                        {},
                        {
                            "source": audit_create_source,
                            "date": data["entry_date"],
                            "description": data["description"],
                            "cash_in": str(data["cash_in"]),
                            "cash_out": str(data["cash_out"]),
                        },
                    )
                uow.commit()
                return created_id

            old = uow.cash_write.get_entry_in_month(entry_id, int(m["id"]))
            if old is None:
                raise NotFoundError("الحركة غير موجودة.")
            if uow.cash_write.is_entry_linked_to_custody(entry_id):
                raise ConflictError(
                    "هذه الحركة مرتبطة بعهدة موظف ولا يمكن تعديلها أو حذفها من كشف الخزينة؛ راجع قسم العهد."
                )
            data["warning"] = preserve_non_date_warnings(old["warning"], data["warning"])
            uow.cash_write.update_entry(entry_id, int(m["id"]), data, old)
            uow.commit()
            return entry_id


class DeleteCashEntryUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(self, actor: Actor, entry_id: int) -> tuple[int, int]:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        with self._uow_factory() as uow:
            old = uow.cash_write.get_entry_with_period(entry_id)
            if old is None:
                raise NotFoundError("الحركة غير موجودة.")
            if uow.cash_write.is_entry_linked_to_custody(entry_id):
                raise ConflictError(
                    "هذه الحركة مرتبطة بعهدة موظف ولا يمكن تعديلها أو حذفها من كشف الخزينة؛ راجع قسم العهد."
                )
            uow.cash_write.delete_entry(entry_id, old)
            uow.commit()
            return int(old["year"]), int(old["month"])


class AddLineItemUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(
        self,
        entry_id: int,
        *,
        item_name: str,
        raw_quantity: object,
        unit: str,
        raw_unit_price: object,
        category: str,
        notes: str,
    ) -> int:
        name = str(item_name or "").strip()
        try:
            qty = float(raw_quantity)
            price = float(raw_unit_price)
        except (ValueError, TypeError) as exc:
            raise ValidationError("الكمية أو سعر الوحدة غير صالح.") from exc
        if not name or len(name) > 200 or qty <= 0 or qty > 1e9 or price < 0 or price > 1e12:
            raise ValidationError("بيانات الصنف غير صالحة.")
        with self._uow_factory() as uow:
            entry = uow.cash_write.get_entry(entry_id)
            if entry is None:
                raise NotFoundError("الحركة غير موجودة.")
            if float(entry["cash_out"] or 0) <= 0:
                raise ValidationError("لا يمكن إضافة أصناف مشتريات لحركة وارد.")
            if uow.allowances.get_advance_by_cash_entry(entry_id) is not None:
                raise ConflictError("هذه الحركة تسليم عهدة؛ تُسجل المصروفات من تفاصيل العهدة وليس كأصناف مشتريات.")
            line_id = uow.cash_write.add_line_item(
                entry_id,
                name,
                qty,
                str(unit or "")[:40],
                price,
                str(category or "")[:100],
                str(notes or "")[:500],
            )
            uow.commit()
            return line_id


class DeleteLineItemUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(self, entry_id: int, line_id: int) -> None:
        with self._uow_factory() as uow:
            if uow.cash_write.get_entry(entry_id) is None:
                raise NotFoundError("الحركة غير موجودة.")
            uow.cash_write.delete_line_item(line_id, entry_id)
            uow.commit()
