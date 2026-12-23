"""Exact integer-cents monetary value object backed by Decimal."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from smart.domain.errors import ValidationError

MAX_MONEY = Decimal("100000000")


@dataclass(frozen=True, order=True)
class Money:
    cents: int

    @classmethod
    def zero(cls) -> "Money":
        return cls(0)

    @classmethod
    def from_decimal_input(
        cls,
        raw: object,
        *,
        allow_negative: bool = False,
        allow_zero: bool = True,
        max_abs: Decimal = MAX_MONEY,
        error_message: str = "مبلغ غير صالح.",
    ) -> "Money":
        try:
            cleaned = str(raw).replace(",", "").strip()
            value = Decimal(cleaned)
            if not value.is_finite() or abs(value) > max_abs:
                raise ValueError("out of range")
            if value < 0 and not allow_negative:
                raise ValueError("negative")
            if value == 0 and not allow_zero:
                raise ValueError("zero")
            cents = int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return cls(cents)
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValidationError(error_message) from exc

    @classmethod
    def from_float_amount(cls, value: float | int | Decimal | None) -> "Money":
        if value is None:
            return cls(0)
        return cls(int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))

    def to_float(self) -> float:
        return round(self.cents / 100, 2)

    def format(self) -> str:
        return f"{self.cents / 100:,.2f}"

    def __add__(self, other: "Money") -> "Money":
        return Money(self.cents + other.cents)

    def __sub__(self, other: "Money") -> "Money":
        return Money(self.cents - other.cents)
