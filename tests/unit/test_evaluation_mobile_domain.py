from __future__ import annotations

import pytest

from smart.domain.errors import ValidationError
from smart.domain.evaluation.rules import (
    compute_evaluation_percent,
    compute_kpi_average,
    compute_kpi_result,
    compute_legacy_review_score,
    rating_label,
    validate_category_weights,
    validate_evaluation_period,
)
from smart.domain.mobile.rules import compute_outflow_split, month_nav, normalize_month, tabs_for


def test_evaluation_percent_and_labels():
    scores = [
        {"category": "وظيفية", "weight": 60, "rating": 5},  # 100
        {"category": "وظيفية", "weight": 40, "rating": 4},  # 80 -> weighted avg 92
        {"category": "شخصية", "weight": 100, "rating": 4},  # 80
    ]
    groups, overall = compute_evaluation_percent(scores, (50, 50))
    assert groups == {"وظيفية": 92.0, "شخصية": 80.0}
    assert overall == 86.0
    assert rating_label(95) == "ممتاز"
    assert rating_label(86) == "جيد جدًا"
    assert rating_label(65) == "جيد"
    assert rating_label(45) == "مقبول"
    assert rating_label(20) == "ضعيف"
    assert rating_label(None) == "لا يوجد تقييم"


def test_evaluation_weights_and_period_validation():
    assert validate_category_weights(60, 40) == (60, 40)
    with pytest.raises(ValidationError):
        validate_category_weights(60, 30)
    with pytest.raises(ValidationError):
        validate_evaluation_period(2026, 13)


def test_kpi_and_legacy_calculations():
    assert compute_kpi_result(None, 100, "up") is None
    assert compute_kpi_result(150, 100, "up") == 120.0
    assert compute_kpi_result(5, 10, "down") == 120.0
    assert compute_kpi_result(20, 10, "down") == 50.0
    assert compute_kpi_average(
        [
            {"data": {"weight": 2}, "result": 100.0},
            {"data": {"weight": 1}, "result": 70.0},
            {"data": {"weight": 5}, "result": None},
        ]
    ) == 90.0
    assert (
        compute_legacy_review_score(
            [
                {"included": 1, "weight": 50, "rating": 4},
                {"included": 0, "weight": 50, "rating": 1},
            ]
        )
        == 80.0
    )


def test_mobile_rules():
    assert [t[0] for t in tabs_for("manager", set())] == ["treasury", "mills", "ops"]
    assert [t[0] for t in tabs_for("staff", {"staff_mills", "cash_view"})] == ["treasury", "mills"]
    assert [t[0] for t in tabs_for("mills_manager", {"mills_view", "merchants_view"})] == ["mills", "ops"]
    assert month_nav("2026-01") == ("2025-12", "2026-02")
    assert month_nav("2026-12") == ("2026-11", "2027-01")
    assert normalize_month("2026-05", "2026-12") == "2026-05"
    assert normalize_month("bad", "2026-12") == "2026-12"
    assert compute_outflow_split(0, 0) == {"manager": 0, "custody": 0}
    assert compute_outflow_split(1000, 250) == {"manager": 25, "custody": 75}
