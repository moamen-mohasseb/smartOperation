"""Reserve vault domain entities and pure calculations."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Sequence

from smart.domain.errors import ConflictError, ValidationError
from smart.domain.money import Money
from smart.domain.reserve.entities import ReserveEntry, ReserveLedgerSummary, ReserveSettings


def parse_reserve_opening(
    raw_amount: object,
    raw_date: str | None,
    *,
    has_existing_entries: bool,
    has_existing_settings: bool,
) -> ReserveSettings:
    if has_existing_entries and has_existing_settings:
        raise ConflictError(
            "لا يمكن تعديل الافتتاحي بعد وجود حركات. أضف حركة تسوية موثقة بدلاً من ذلك."
        )
    money = Money.from_decimal_input(
        raw_amount, allow_negative=True, allow_zero=True, error_message="مبلغ افتتاحي غير صالح."
    )
    try:
        day = date.fromisoformat((raw_date or "").strip()).isoformat()
    except (ValueError, TypeError) as exc:
        raise ValidationError("تاريخ الرصيد الافتتاحي غير صالح.") from exc
    return ReserveSettings(opening_cents=money.cents, opening_date=day)


def parse_reserve_entry(
    *,
    raw_date: str | None,
    description: str | None,
    raw_received: object,
    raw_paid: object,
    category: str = "",
    counterparty: str = "",
    voucher: str = "",
    note: str = "",
) -> ReserveEntry:
    try:
        day = date.fromisoformat((raw_date or "").strip()).isoformat()
    except (ValueError, TypeError) as exc:
        raise ValidationError("تاريخ الحركة غير صالح.") from exc

    desc = (description or "").strip()
    if not desc:
        raise ValidationError("البيان مطلوب.")

    received = Money.from_decimal_input(
        raw_received if raw_received not in (None, "") else "0",
        allow_negative=False,
        allow_zero=True,
        error_message="مبلغ الوارد غير صالح.",
    )
    paid = Money.from_decimal_input(
        raw_paid if raw_paid not in (None, "") else "0",
        allow_negative=False,
        allow_zero=True,
        error_message="مبلغ المنصرف غير صالح.",
    )
    if (received.cents > 0) == (paid.cents > 0):
        raise ValidationError("يجب إدخال مبلغ وارد أو منصرف فقط.")

    return ReserveEntry(
        id=None,
        date=day,
        description=desc,
        category=(category or "").strip(),
        counterparty=(counterparty or "").strip(),
        voucher=(voucher or "").strip(),
        received_cents=received.cents,
        paid_cents=paid.cents,
        note=(note or "").strip(),
    )


def build_reserve_summary(
    settings: ReserveSettings | None,
    entries: Sequence[ReserveEntry],
    main_balance_cents: int,
) -> ReserveLedgerSummary:
    opening = settings.opening_cents if settings else 0
    running = opening
    total_in = 0
    total_out = 0
    rows: list[tuple[ReserveEntry, int]] = []
    for entry in entries:
        running += entry.received_cents - entry.paid_cents
        total_in += entry.received_cents
        total_out += entry.paid_cents
        rows.append((entry, running))
    return ReserveLedgerSummary(
        settings=settings,
        opening_cents=opening,
        total_in_cents=total_in,
        total_out_cents=total_out,
        balance_cents=running,
        main_balance_cents=main_balance_cents,
        rows=rows,
    )
