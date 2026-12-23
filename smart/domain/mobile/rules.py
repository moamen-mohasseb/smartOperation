"""Pure policy and formatting rules for the SMART mobile dashboards (/m/)."""
from __future__ import annotations

import re
from typing import Iterable

TABS: tuple[tuple[str, str, str], ...] = (
    ("treasury", "الخزينة", "🏦"),
    ("mills", "مطاحن الأقصر", "🌾"),
    ("ops", "عمليات الأقصر", "🧾"),
)


def tabs_for(role: str | None, perms: Iterable[str]) -> list[tuple[str, str, str]]:
    """Return allowed mobile tabs using the same permission matrix as desktop."""
    perm_set = set(perms or ())
    if role == "manager":
        return list(TABS)
    allowed: list[str] = []
    if "cash_view" in perm_set:
        allowed.append("treasury")
    if ("staff_mills" in perm_set) if role == "staff" else ("mills_view" in perm_set):
        allowed.append("mills")
    if "merchants_view" in perm_set:
        allowed.append("ops")
    return [tab for tab in TABS if tab[0] in allowed]


def month_nav(month: str) -> tuple[str, str]:
    year, num = map(int, month.split("-"))
    prev_m = f"{year - 1}-12" if num == 1 else f"{year}-{num - 1:02d}"
    next_m = f"{year + 1}-01" if num == 12 else f"{year}-{num + 1:02d}"
    return prev_m, next_m


def normalize_month(raw: str | None, fallback: str) -> str:
    val = str(raw or "").strip()
    return val if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", val) else fallback


def compute_outflow_split(total_out: float, manager_out: float) -> dict[str, int]:
    if not total_out:
        return {"manager": 0, "custody": 0}
    mgr_pct = round(100 * manager_out / total_out)
    return {"manager": mgr_pct, "custody": 100 - mgr_pct}
