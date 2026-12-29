from __future__ import annotations

import pytest

from smart.domain.merchants.rules import (
    extract_merchant_amount,
    is_mill_name,
    normalize_gov_key,
    parse_merchant_amount,
    reconcile_zero_amount_match,
    summarize_mill_payments,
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


def test_is_mill_name_and_gov_normalization():
    assert is_mill_name("Luxor Flour Mill", None) is True
    assert is_mill_name("مطحن النور", "") is True
    assert is_mill_name("", "", "ALPHA MILL POS") is True
    assert is_mill_name("سوبر ماركت الأمل", "El-Amal Market") is False
    assert is_mill_name(None, "   ") is False

    assert normalize_gov_key("أسيوط") == normalize_gov_key("اسيوط")
    assert normalize_gov_key("الإسماعيلية") == normalize_gov_key("الأسماعيلية")
    assert normalize_gov_key("كفر الشيخ") == normalize_gov_key("كفرالشيخ")
    assert normalize_gov_key("مرسى مطروح") == normalize_gov_key("مطروح")
    assert normalize_gov_key("Menufia") == normalize_gov_key("المنوفية")


def test_summarize_mill_payments_merges_and_totals():
    rows = [
        {"merchant_id": 1, "name": "مطحن الأقصر", "termid": "SM1", "gov": "الأقصر", "op_type": "PSP", "tx_count": 3, "total_amount": 1500.5},
        {"merchant_id": 1, "name": "مطحن الأقصر", "termid": "H1", "gov": "الأقصر", "op_type": "CICO", "tx_count": 2, "total_amount": 500.25},
        {"merchant_id": None, "name": "Nile Mill", "termid": "SM9", "gov": "الأقصر", "op_type": "PSP", "tx_count": 4, "total_amount": 3000.0},
    ]
    out, summary = summarize_mill_payments(rows)
    assert len(out) == 2
    assert out[0]["name"] == "Nile Mill"
    assert out[0]["total_amount"] == 3000.0
    assert out[1]["merchant_id"] == 1
    assert out[1]["types"] == "CICO,PSP"
    assert out[1]["tx_count"] == 5
    assert out[1]["total_amount"] == 2000.75
    assert summary == {"count": 2, "tx_count": 9, "total_amount": 5000.75}
