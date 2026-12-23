"""Pure business rules for employee evaluations and measurable KPIs."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from smart.domain.errors import ValidationError

EVAL_CATEGORIES = ("وظيفية", "شخصية")


def compute_evaluation_percent(
    scores: Sequence[Mapping[str, Any]], weights: tuple[float, float]
) -> tuple[dict[str, float | None], float | None]:
    """Return `(group_percentages, overall_percentage)` for a set of criterion scores."""
    groups: dict[str, float | None] = {}
    for cat in EVAL_CATEGORIES:
        items = [s for s in scores if s["category"] == cat and float(s["weight"]) > 0]
        total_w = sum(float(s["weight"]) for s in items)
        groups[cat] = (
            round(20 * sum(float(s["weight"]) * int(s["rating"]) for s in items) / total_w, 2)
            if total_w
            else None
        )
    a, b = weights
    valid = [(v, w) for v, w in ((groups["وظيفية"], a), (groups["شخصية"], b)) if v is not None and w > 0]
    overall = round(sum(v * w for v, w in valid) / sum(w for _, w in valid), 2) if valid else None
    return groups, overall


def rating_label(score: float | None) -> str:
    if score is None:
        return "لا يوجد تقييم"
    if score >= 90:
        return "ممتاز"
    if score >= 80:
        return "جيد جدًا"
    if score >= 60:
        return "جيد"
    if score >= 40:
        return "مقبول"
    return "ضعيف"


def validate_evaluation_period(year: int, month: int) -> None:
    if not (1 <= month <= 12 and 2020 <= year <= 2100):
        raise ValidationError("الفترة الزمنية للتقييم غير صالحة.")


def validate_category_weights(functional_weight: float, personal_weight: float) -> tuple[float, float]:
    if functional_weight < 0 or personal_weight < 0 or abs(functional_weight + personal_weight - 100) > 0.001:
        raise ValidationError("يجب أن يكون مجموع وزني الفئتين 100%.")
    return functional_weight, personal_weight


def compute_kpi_result(actual: float | None, target: float, direction: str) -> float | None:
    if actual is None:
        return None
    if direction == "up":
        pct = (actual / target) * 100
    else:
        pct = (target / actual if actual > 0 else 1.2) * 100
    return min(120.0, round(pct, 1))


def compute_kpi_average(entries: Sequence[dict[str, Any]]) -> float | None:
    valid = [x for x in entries if x["result"] is not None]
    if not valid:
        return None
    total_w = sum(float(x["data"]["weight"]) for x in valid)
    if not total_w:
        return None
    return round(sum(float(x["result"]) * float(x["data"]["weight"]) for x in valid) / total_w, 1)


def compute_legacy_review_score(items: Sequence[Mapping[str, Any]]) -> float | None:
    valid = [i for i in items if i["included"] and float(i["weight"]) > 0]
    if not valid:
        return None
    return round(
        sum(float(i["weight"]) * float(i["rating"]) for i in valid)
        / sum(float(i["weight"]) for i in valid)
        * 20,
        2,
    )
