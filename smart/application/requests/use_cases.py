"""Staff cash & review requests application use cases."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping

from smart.application.ports.clock import Clock, SystemClock
from smart.application.settlements.use_cases import refresh_all_snapshots
from smart.domain.auth.entities import Actor
from smart.domain.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from smart.domain.money import Money
from smart.domain.requests.rules import (
    build_cancel_badge,
    validate_advance_request_purpose,
    validate_request_decision,
    validate_review_action,
    validate_review_target_selection,
)


def _row_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _money_float(value: object) -> float:
    try:
        d = Decimal(str(value).replace(",", "").strip())
        if not d.is_finite() or d < 0:
            raise ValueError()
        return float(d.quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError("قيمة المبلغ غير صحيحة.") from exc


class SubmitAdvanceRequestUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(self, employee_id: int, raw_amount: object, purpose: str | None) -> int:
        amount_cents = Money.from_decimal_input(
            raw_amount,
            allow_negative=False,
            allow_zero=False,
            error_message="المبلغ يجب أن يكون رقمًا موجبًا.",
        ).cents
        clean_purpose = validate_advance_request_purpose(purpose)
        with self._uow_factory() as uow:
            req_id = uow.requests.add_advance_request(employee_id, amount_cents, clean_purpose)
            uow.commit()
            return req_id


class SubmitReviewRequestUseCase:
    def __init__(self, ops_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = ops_uow_factory

    def execute(
        self,
        *,
        employee_id: int,
        raw_cash_id: str | None,
        raw_spending_id: str | None,
        note: str | None,
    ) -> int:
        clean_note = str(note or "").strip()[:1500]
        if not clean_note:
            raise ValidationError("سبب المراجعة مطلوب.")
        target_type, target_id = validate_review_target_selection(raw_cash_id, raw_spending_id)
        with self._uow_factory() as uow:
            if target_type == "cash":
                target = uow.cash_write.get_entry(target_id)
            else:
                target = uow.allowances.get_spending_for_employee(target_id, employee_id)
            if target is None:
                raise NotFoundError("الحركة المطلوبة غير موجودة.")
            req_id = uow.requests.add_review_request(
                employee_id, target_type, target_id, clean_note, _row_dict(target)
            )
            uow.commit()
            return req_id


class DecideAdvanceRequestUseCase:
    """Approves or rejects an employee advance request, issuing custody and treasury deduction on approval."""

    def __init__(self, immediate_uow_factory: Callable[[], Any], clock: Clock | None = None) -> None:
        self._uow_factory = immediate_uow_factory
        self._clock = clock or SystemClock()

    def execute(self, actor: Actor, request_id: int, decision: str, manager_note: str | None) -> int | None:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        now_iso = datetime.now().isoformat(timespec="seconds")
        clean_note = str(manager_note or "").strip()[:1500]
        actor_name = actor.username or "manager"
        with self._uow_factory() as uow:
            req = uow.requests.get_request(request_id, kind="advance")
            if req is None:
                raise NotFoundError("الطلب غير موجود.")
            valid_status = validate_request_decision(decision, str(req["status"]))
            advance_id: int | None = None
            if valid_status == "approved":
                employee_id = int(req["employee_id"])
                amount_cents = int(req["amount_cents"] or 0)
                if amount_cents <= 0:
                    raise ValidationError("مبلغ العهدة يجب أن يكون رقمًا موجبًا.")
                employee = uow.allowances.get_active_employee(employee_id)
                if employee is None:
                    raise ValidationError("الموظف غير موجود أو موقوف.")
                paid_day = self._clock.today()
                paid_date_iso = paid_day.isoformat()
                voucher = f"REQ-{request_id}"
                purpose = str(req["purpose"] or "")
                month = uow.cash_write.get_or_create_month(paid_day.year, paid_day.month, create=True)
                cash_entry_id = uow.cash_write.insert_entry(
                    int(month["id"]),
                    {
                        "entry_date": paid_date_iso,
                        "voucher": voucher,
                        "description": f"عهدة معتمدة للموظف {employee['name']}",
                        "category": "عهدة",
                        "cash_in": 0.0,
                        "cash_out": amount_cents / 100,
                        "warning": "",
                        "note": purpose,
                        "cash_source": "",
                        "payee": str(employee["name"]),
                        "payment_method": "",
                        "invoice_no": "",
                    },
                )
                advance_id = uow.allowances.create_advance(
                    employee_id, amount_cents, paid_date_iso, cash_entry_id, voucher, purpose
                )
                if uow.settlements.get_base():
                    refresh_all_snapshots(uow, only_missing=False, from_date=paid_date_iso)
            uow.requests.decide_request(
                request_id,
                valid_status,
                now_iso,
                actor_name,
                clean_note,
                valid_status,
                advance_id=advance_id,
            )
            uow.commit()
            return advance_id


class HandleReviewActionUseCase:
    """Executes approve / change / cancel atomically with custody & settlement sync."""

    def __init__(self, immediate_uow_factory: Callable[[], Any]) -> None:
        self._uow_factory = immediate_uow_factory

    def execute(
        self,
        actor: Actor,
        *,
        request_id: int,
        action: str,
        manager_note: str | None,
        form_data: Mapping[str, str],
    ) -> str:
        if not actor.is_manager_like:
            raise PermissionDeniedError()
        actor_name = actor.username or "المدير"
        now_iso = datetime.now().isoformat(timespec="seconds")

        with self._uow_factory() as uow:
            uow.ensure_cancellation_schema()
            req = uow.requests.get_request(request_id, kind="review")
            if req is None:
                raise NotFoundError("طلب المراجعة غير موجود.")
            clean_action, note = validate_review_action(action, manager_note, str(req["status"]))
            target_type = str(req["target_type"] or ("cash" if req["cash_entry_id"] else "spending"))
            target_id = int(req["target_id"] or req["cash_entry_id"] or req["spending_id"])

            if clean_action == "approve":
                before, after = self._approve(uow, target_type, target_id, now_iso)
                req_status = "approved"
            elif clean_action == "change":
                before, after = self._change(uow, target_type, target_id, form_data, note, now_iso)
                req_status = "approved"
            else:
                before, after = self._cancel(
                    uow, target_type, target_id, actor_name, now_iso, note or str(req["note"] or "إلغاء بقرار المدير")
                )
                req_status = "rejected"

            uow.requests.decide_request(request_id, req_status, now_iso, actor_name, note, clean_action)
            uow.requests.log_review_decision(
                request_id=request_id,
                target_type=target_type,
                target_id=target_id,
                action=clean_action,
                actor_name=actor_name,
                before=before,
                after=after,
                manager_note=note,
                now_iso=now_iso,
                cancel_reason=note if clean_action == "cancel" else "",
            )
            uow.commit()
            return clean_action

    def _approve(self, uow: Any, target_type: str, target_id: int, now_iso: str) -> tuple[dict, dict]:
        if target_type == "cash":
            row = uow.cash_write.get_entry(target_id)
            if row is None:
                raise NotFoundError("حركة الخزينة غير موجودة.")
            data = _row_dict(row)
            return data, data
        row = uow.allowances.get_spending(target_id)
        if row is None:
            raise NotFoundError("مصروف العهدة غير موجود.")
        before = _row_dict(row)
        if row["status"] == "pending":
            uow.allowances.update_spending_status(
                target_id, "approved", "اعتماد كما هو بعد طلب المراجعة", now_iso
            )
            row = uow.allowances.get_spending(target_id)
        return before, _row_dict(row)

    def _change(
        self,
        uow: Any,
        target_type: str,
        target_id: int,
        form_data: Mapping[str, str],
        manager_note: str,
        now_iso: str,
    ) -> tuple[dict, dict]:
        if target_type == "cash":
            old = uow.cash_write.get_entry(target_id)
            if old is None:
                raise NotFoundError("حركة الخزينة غير موجودة.")
            day = str(form_data.get("entry_date", "")).strip()
            try:
                day_obj = date.fromisoformat(day)
            except ValueError as exc:
                raise ValidationError("تاريخ الحركة غير صحيح.") from exc
            description = str(form_data.get("description", "")).strip()[:1000]
            if not description:
                raise ValidationError("البيان مطلوب.")
            cin = _money_float(form_data.get("cash_in", "0"))
            cout = _money_float(form_data.get("cash_out", "0"))
            if (cin > 0) == (cout > 0):
                raise ValidationError("يجب إدخال وارد أو منصرف فقط، وليس الاثنين معًا أو تركهما صفرًا.")
            base = uow.settlements.get_base()
            if base and day < base.start_date:
                raise ValidationError(f"لا يمكن نقل الحركة إلى تاريخ يسبق بداية كشف التسويات ({base.start_date}).")

            month = uow.cash_write.get_or_create_month(day_obj.year, day_obj.month, create=True)
            adv = uow.allowances.get_advance_by_cash_entry(target_id)
            if adv:
                if cin or not cout:
                    raise ValidationError("حركة تسليم العهدة يجب أن تظل منصرفًا.")
                totals = uow.allowances.advance_totals(int(adv["id"]))
                assert totals is not None
                _, used, returned = totals
                new_cents = int(Decimal(str(cout)) * 100)
                if new_cents < used + returned:
                    raise ValidationError("لا يمكن تخفيض العهدة إلى أقل من المصروف والمرتجع المسجلين.")
                uow.allowances.update_advance_from_cash_edit(int(adv["id"]), new_cents, day)

            ret = uow.allowances.get_return_by_cash_entry(target_id)
            if ret:
                if cout or not cin:
                    raise ValidationError("حركة المرتجع يجب أن تظل واردًا.")
                new_cents = int(Decimal(str(cin)) * 100)
                uow.allowances.update_return_from_cash_edit(int(ret["id"]), new_cents, day)

            before = _row_dict(old)
            uow.cash_write.update_entry(
                target_id,
                int(month["id"]),
                {
                    "entry_date": day,
                    "voucher": str(form_data.get("voucher", "")).strip()[:120],
                    "description": description,
                    "category": str(form_data.get("category", "")).strip()[:120] or "مصروفات أخرى",
                    "payee": str(form_data.get("payee", "")).strip()[:200],
                    "cash_in": cin,
                    "cash_out": cout,
                    "note": str(form_data.get("note", "")).strip()[:1500],
                    "warning": str(old["warning"] or ""),
                    "cash_source": str(old["cash_source"] or "") if "cash_source" in old.keys() else "",
                    "payment_method": str(old["payment_method"] or "") if "payment_method" in old.keys() else "",
                    "invoice_no": str(old["invoice_no"] or "") if "invoice_no" in old.keys() else "",
                },
                old,
            )
            after = _row_dict(uow.cash_write.get_entry(target_id))
            uow.cash_write.add_audit("staff_review_edit", target_id, before, after)
            if base:
                refresh_all_snapshots(uow, only_missing=False, from_date=None)
            return before, after

        if target_type == "spending":
            old = uow.allowances.get_spending(target_id)
            if old is None:
                raise NotFoundError("مصروف العهدة غير موجود.")
            day = str(form_data.get("spend_date", "")).strip()
            try:
                date.fromisoformat(day)
            except ValueError as exc:
                raise ValidationError("تاريخ المصروف غير صحيح.") from exc
            payee = str(form_data.get("payee", "")).strip()[:200]
            category = str(form_data.get("category", "")).strip()[:120]
            description = str(form_data.get("description", "")).strip()[:1000]
            invoice = str(form_data.get("invoice", "")).strip()[:120]
            amount_cents = Money.from_decimal_input(
                form_data.get("amount"),
                allow_negative=False,
                allow_zero=False,
                error_message="المبلغ يجب أن يكون رقمًا موجبًا.",
            ).cents
            if not payee or not category or not description:
                raise ValidationError("المستفيد والبند والبيان حقول مطلوبة.")
            before = _row_dict(old)
            after = uow.allowances.update_spending_full(
                target_id,
                spend_date=day,
                payee=payee,
                category=category,
                description=description,
                invoice=invoice,
                amount_cents=amount_cents,
                reviewed_at=now_iso,
                review_note="تم التعديل والاعتماد: " + manager_note,
            )
            return before, after

        raise ValidationError("نوع الحركة غير مدعوم.")

    def _cancel(
        self, uow: Any, target_type: str, target_id: int, actor_name: str, now_iso: str, reason: str
    ) -> tuple[dict, dict]:
        if target_type == "spending":
            old = uow.allowances.get_spending(target_id)
            if old is None:
                raise NotFoundError("مصروف العهدة غير موجود.")
            if old["status"] == "rejected":
                raise ConflictError("المصروف ملغى بالفعل.")
            before = _row_dict(old)
            uow.allowances.update_spending_status(
                target_id,
                "rejected",
                f"ملغى بواسطة {actor_name} بتاريخ {now_iso} — السبب: {reason}",
                now_iso,
            )
            after = _row_dict(uow.allowances.get_spending(target_id))
            totals = uow.allowances.advance_totals(int(old["advance_id"]))
            adv_row = uow.allowances.get_advance(int(old["advance_id"]))
            if totals:
                amt, spent, returned = totals
                after["recalculated_employee_remaining"] = (amt - spent - returned) / 100.0
            after.update(
                {
                    "employee_id": int(adv_row["employee_id"]) if adv_row else None,
                    "cancelled_by": actor_name,
                    "cancelled_at": now_iso,
                    "cancel_reason": reason,
                }
            )
            if uow.settlements.get_base():
                refresh_all_snapshots(uow, only_missing=False, from_date=None)
            return before, after

        if target_type != "cash":
            raise ValidationError("نوع الحركة غير مدعوم.")

        old = uow.cash_write.get_entry(target_id)
        if old is None:
            raise NotFoundError("حركة الخزينة غير موجودة.")
        if old["is_cancelled"]:
            raise ConflictError("الحركة ملغاة بالفعل.")
        before = _row_dict(old)
        badge = build_cancel_badge(now_iso, actor_name, reason)
        new_note = f"{old['note']} {badge}".strip() if old["note"] else badge
        after = uow.cash_write.cancel_entry(target_id, now_iso, actor_name, reason, new_note)

        custody_recalc = None
        adv = uow.allowances.get_advance_by_cash_entry(target_id)
        if adv:
            uow.allowances.cancel_advance_and_pending_spending(int(adv["id"]), badge, now_iso, reason)
            totals = uow.allowances.advance_totals(int(adv["id"]))
            if totals:
                amt, spent, returned = totals
                custody_recalc = {
                    "advance_id": int(adv["id"]),
                    "employee_id": int(adv["employee_id"]),
                    "handed": 0.0,
                    "spent": spent / 100.0,
                    "returned": returned / 100.0,
                    "recalculated_remaining": (amt - spent - returned) / 100.0,
                }
        else:
            ret = uow.allowances.get_return_by_cash_entry(target_id)
            if ret:
                uow.allowances.cancel_return(int(ret["id"]), badge)
                totals = uow.allowances.advance_totals(int(ret["advance_id"]))
                parent_adv = uow.allowances.get_advance(int(ret["advance_id"]))
                if totals and parent_adv:
                    amt, spent, returned = totals
                    custody_recalc = {
                        "advance_id": int(parent_adv["id"]),
                        "employee_id": int(parent_adv["employee_id"]),
                        "spent": spent / 100.0,
                        "returned": returned / 100.0,
                        "recalculated_remaining": (amt - spent - returned) / 100.0,
                    }

        after.update({"cancelled_by": actor_name, "cancelled_at": now_iso, "cancel_reason": reason})
        if custody_recalc:
            after["custody_recalculation"] = custody_recalc
        uow.cash_write.add_audit("staff_review_cancel", target_id, before, after)
        if uow.settlements.get_base():
            refresh_all_snapshots(uow, only_missing=False, from_date=None)
        return before, after
