"""Pure business rules for employee advances (عهد الموظفين)."""
from __future__ import annotations

from typing import Any, Sequence

from smart.domain.errors import ConflictError, ValidationError


def summarize_advance(amount_cents: int, spent_cents: int, returned_cents: int) -> tuple[int, int, int]:
    """Return `(remaining_cents, spent_cents, returned_cents)`."""
    remaining = int(amount_cents) - int(spent_cents) - int(returned_cents)
    return remaining, int(spent_cents), int(returned_cents)


def split_expense_across_advances(
    amount_cents: int, advances: Sequence[dict[str, Any]]
) -> list[tuple[int, int]]:
    """Allocate an expense FIFO across the employee's oldest advances with remaining balance.

    Each item in `advances` must contain `id` and `remaining`.
    """
    if amount_cents <= 0:
        raise ValidationError("المبلغ يجب أن يكون رقمًا موجبًا.")
    total_remaining = sum(max(0, int(a["remaining"])) for a in advances)
    if amount_cents > total_remaining:
        raise ConflictError("رفض الحفظ: المصروف يتجاوز إجمالي المتاح للصرف.")

    parts: list[tuple[int, int]] = []
    left = amount_cents
    for adv in advances:
        available = max(0, int(adv["remaining"]))
        if available <= 0:
            continue
        take = min(left, available)
        parts.append((int(adv["id"]), take))
        left -= take
        if left == 0:
            break
    return parts


def validate_single_advance_expense(amount_cents: int, available_cents: int) -> None:
    if amount_cents <= 0:
        raise ValidationError("المبلغ يجب أن يكون رقمًا موجبًا.")
    if amount_cents > available_cents:
        raise ConflictError("رفض الحفظ: المصروف يتجاوز المبلغ المتبقي في العهدة.")


def validate_advance_return(amount_cents: int, available_cents: int) -> None:
    if amount_cents <= 0:
        raise ValidationError("المبلغ يجب أن يكون رقمًا موجبًا.")
    if amount_cents > available_cents:
        raise ConflictError("المبلغ المرتجع يتجاوز رصيد العهدة.")


def validate_review_decision(decision: str, current_status: str) -> str:
    if decision not in ("approved", "rejected"):
        raise ValidationError("قرار المراجعة غير صالح.")
    if current_status != "pending":
        raise ConflictError("تم اتخاذ قرار على هذا المصروف مسبقًا.")
    return decision
