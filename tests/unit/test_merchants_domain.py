from __future__ import annotations

import pytest

from smart.domain.merchants.rules import (
    extract_merchant_amount,
    parse_merchant_amount,
    reconcile_zero_amount_match,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 0.0),
        (True, 0.0),
        (125, 125.0),
        (99.5, 99.5),
        ("  1,250.75 EGP ", 1250.75),
        ("1.250,75", 1250.75),
        ("350,50", 350.5),
        ("1,500", 1500.0),
        ("", 0.0),
        ("abc", 0.0),
    ],
)
def test_parse_merchant_amount(raw, expected: float):
    assert parse_merchant_amount(raw) == expected


def test_extract_merchant_amount_priority():
    row = {"amount": "", "total_amount": "250.50", "net_amount": "240.00"}
    assert extract_merchant_amount(lambda r, c: r.get(c), row) == 250.5

    row2 = {"amount": None, "total_amount": None, "net_amount": "120,25"}
    assert extract_merchant_amount(lambda r, c: r.get(c), row2) == 120.25

    assert extract_merchant_amount(lambda r, c: None, {}) == 0.0


def test_reconcile_zero_amount_match_decisions():
    assert reconcile_zero_amount_match([], 100.0) == ("insert", None, None)
    assert reconcile_zero_amount_match([{"id": 5, "amount": 0.0}], 100.0) == ("update_zero", 5, None)
    assert reconcile_zero_amount_match(
        [{"id": 5, "amount": 0.0}, {"id": 9, "amount": 100.0}], 100.0
    ) == ("dedupe_zero", 9, 5)
    assert reconcile_zero_amount_match([{"id": 9, "amount": 100.0}], 100.0) == ("skip_exact", 9, None)
    assert reconcile_zero_amount_match([{"id": 5, "amount": 0.0}], 0.0) == ("skip_exact", 5, None)
