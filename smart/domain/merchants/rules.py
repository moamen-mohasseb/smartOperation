"""Pure business rules for merchant transaction amount parsing and zero-amount updates.

Ported cleanly from origin/main commit fac3571 (`update 0 amount merchants sale`).
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Sequence

AMOUNT_COLUMN_PRIORITY = ("amount", "total_amount", "net_amount")


def parse_merchant_amount(value: Any) -> float:
    """Parse US/EU formatted numeric or currency strings into float amounts."""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    cleaned = re.sub(r"[^\d.,\-+]", "", text)
    if not cleaned:
        return 0.0
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[-1]) == 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def extract_merchant_amount(getter: Callable[[Any, str], Any], row: Any) -> float:
    """Extract amount using priority order: amount -> total_amount -> net_amount."""
    for col in AMOUNT_COLUMN_PRIORITY:
        val = getter(row, col)
        if val not in (None, ""):
            return parse_merchant_amount(val)
    return 0.0


def reconcile_zero_amount_match(
    matches: Sequence[Mapping[str, Any]], incoming_amount: float
) -> tuple[str, int | None, int | None]:
    """Decide how to handle an incoming merchant transaction against existing matches.

    Returns `(action, target_id, stale_zero_id)`:
    - `("dedupe_zero", exact_id, zero_id)`: real row exists; delete stale zero row & refresh metadata.
    - `("update_zero", zero_id, None)`: update existing zero row's amount & metadata.
    - `("skip_exact", exact_id, None)`: exact amount already stored; refresh missing metadata only.
    - `("insert", None, None)`: no matching row; insert new transaction.
    """
    zero_rows = [r for r in matches if float(r["amount"] or 0.0) == 0.0]
    exact_rows = [r for r in matches if float(r["amount"] or 0.0) == incoming_amount]

    if zero_rows and incoming_amount != 0.0:
        zero_id = int(zero_rows[0]["id"])
        if exact_rows:
            return "dedupe_zero", int(exact_rows[0]["id"]), zero_id
        return "update_zero", zero_id, None

    if exact_rows:
        return "skip_exact", int(exact_rows[0]["id"]), None

    return "insert", None, None
