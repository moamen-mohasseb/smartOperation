from __future__ import annotations

import pytest

from smart.domain.errors import ValidationError
from smart.domain.money import Money


def test_money_parses_commas_and_rounds_half_up():
    assert Money.from_decimal_input("1,250.555").cents == 125056
    assert Money.from_decimal_input("283.50") + Money.from_decimal_input("116.50") == Money(40000)
    assert Money(123456).format() == "1,234.56"


@pytest.mark.parametrize("bad", ["", "abc", "NaN", "inf", "-5", "999999999"])
def test_money_rejects_invalid_values(bad: str):
    with pytest.raises(ValidationError):
        Money.from_decimal_input(bad)


def test_money_allows_negative_when_requested():
    assert Money.from_decimal_input("-15.25", allow_negative=True).cents == -1525
