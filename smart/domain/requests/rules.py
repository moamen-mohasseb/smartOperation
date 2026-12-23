"""Pure business rules for staff cash and review requests."""
from __future__ import annotations

from smart.domain.errors import ConflictError, ValidationError


def validate_advance_request_purpose(purpose: str | None) -> str:
    cleaned = str(purpose or "").strip()[:1500]
    if not cleaned:
        raise ValidationError("الغرض من العهدة مطلوب.")
    return cleaned


def validate_review_target_selection(raw_cash_id: str | None, raw_spending_id: str | None) -> tuple[str, int]:
    has_cash = str(raw_cash_id or "").strip()
    has_spending = str(raw_spending_id or "").strip()
    if bool(has_cash) == bool(has_spending):
        raise ValidationError("يجب اختيار حركة واحدة فقط للمراجعة.")
    try:
        target_id = int(has_cash or has_spending)
    except ValueError as exc:
        raise ValidationError("معرّف الحركة غير صالح.") from exc
    if target_id <= 0:
        raise ValidationError("معرّف الحركة غير صالح.")
    return ("cash" if has_cash else "spending"), target_id


def validate_request_decision(decision: str, current_status: str) -> str:
    if decision not in ("approved", "rejected"):
        raise ValidationError("قرار الطلب غير صالح.")
    if current_status != "pending":
        raise ConflictError("تم اتخاذ قرار على هذا الطلب مسبقًا.")
    return decision


def validate_review_action(action: str, manager_note: str | None, current_status: str) -> tuple[str, str]:
    clean_action = str(action or "").strip()
    if clean_action not in ("approve", "change", "cancel"):
        raise ValidationError("الإجراء المطلوب غير صالح.")
    if current_status != "pending":
        raise ConflictError("تم اتخاذ قرار على هذا الطلب مسبقًا.")
    note = str(manager_note or "").strip()[:1500]
    if clean_action in ("change", "cancel") and not note:
        raise ValidationError("يرجى كتابة سبب التعديل أو الإلغاء.")
    return clean_action, note


def build_cancel_badge(now_iso: str, actor_name: str, reason: str) -> str:
    return f"[ملغاة بتاريخ {now_iso} بواسطة {actor_name} — السبب: {reason}]"
