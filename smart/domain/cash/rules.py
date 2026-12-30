"""Pure business rules for the main petty-cash ledger."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping, Sequence

from smart.domain.errors import ValidationError

DATE_WARNINGS = (
    "السنة لا تطابق سنة الملف",
    "الشهر لا تطابق شهر الملف",
    "الشهر لا يطابق شهر الملف",
    "التاريخ خارج الفترة المحاسبية المختارة",
    "تاريخ غير مفهوم:",
    "التاريخ غير موجود في المصدر",
)


@dataclass(frozen=True)
class ValidatedCashEntry:
    entry_date: str
    voucher: str
    description: str
    category: str
    cash_in: float
    cash_out: float
    warning: str
    note: str
    cash_source: str
    payee: str
    payment_method: str
    invoice_no: str


def month_bounds(year: int, month: int) -> tuple[str, str]:
    start = f"{year}-{month:02d}-01"
    end = f"{year + 1}-01-01" if month == 12 else f"{year}-{month + 1:02d}-01"
    return start, end


def is_date_outside_period(entry_day: date, year: int, month: int) -> bool:
    return abs((entry_day.year * 12 + entry_day.month) - (year * 12 + month)) > 1


def preserve_non_date_warnings(existing_warning: str | None, new_warning: str) -> str:
    parts = [p.strip() for p in str(existing_warning or "").split("؛") if p.strip()]
    kept = [p for p in parts if not any(p.startswith(prefix) for prefix in DATE_WARNINGS)]
    if new_warning:
        kept.append(new_warning)
    return "؛ ".join(kept)


def validate_cash_entry_input(
    *,
    month_year: int,
    month_number: int,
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
    allow_zero: bool = False,
) -> ValidatedCashEntry:
    desc = str(description or "").strip()
    cat = str(category or "").strip() or "مصروفات أخرى"
    stamp = str(entry_date or "").strip()
    note_clean = str(note or "")

    try:
        day = date.fromisoformat(stamp)
        in_str = str(raw_cash_in if raw_cash_in is not None else "0").replace(",", "").strip() or "0"
        out_str = str(raw_cash_out if raw_cash_out is not None else "0").replace(",", "").strip() or "0"
        amount_in = round(float(in_str), 2)
        amount_out = round(float(out_str), 2)
    except (ValueError, TypeError) as exc:
        raise ValidationError("بيانات التاريخ أو المبلغ غير صالحة.") from exc

    if (
        not desc
        or len(desc) > 500
        or len(cat) > 100
        or len(note_clean) > 2000
        or amount_in < 0
        or amount_out < 0
        or amount_in > 1e12
        or amount_out > 1e12
        or (not allow_zero and amount_in == 0 and amount_out == 0)
        or (amount_in > 0 and amount_out > 0)
    ):
        raise ValidationError("يجب إدخال بيان صالح ومبلغ وارد أو منصرف فقط.")

    warning = "التاريخ خارج الفترة المحاسبية المختارة" if is_date_outside_period(day, month_year, month_number) else ""
    return ValidatedCashEntry(
        entry_date=stamp,
        voucher=str(voucher or "").strip()[:80],
        description=desc,
        category=cat,
        cash_in=amount_in,
        cash_out=amount_out,
        warning=warning,
        note=note_clean.strip(),
        cash_source=str(cash_source or "").strip()[:180],
        payee=str(payee or "").strip()[:180],
        payment_method=str(payment_method or "").strip()[:80],
        invoice_no=str(invoice_no or "").strip()[:80],
    )


def compute_ledger(
    opening: float, entries: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], float, float, float]:
    total_in = 0.0
    total_out = 0.0
    rows: list[dict[str, Any]] = []
    for entry in entries:
        total_in += float(entry["cash_in"] or 0)
        total_out += float(entry["cash_out"] or 0)
        rows.append({"entry": entry, "balance": round(float(opening) + total_in - total_out, 2)})
    total_in_r = round(total_in, 2)
    total_out_r = round(total_out, 2)
    closing = round(float(opening) + total_in_r - total_out_r, 2)
    return rows, total_in_r, total_out_r, closing
