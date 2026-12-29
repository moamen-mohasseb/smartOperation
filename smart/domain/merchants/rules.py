"""Pure business rules for merchant transaction amount parsing and zero-amount updates.

Ported cleanly from origin/main commit fac3571 (`update 0 amount merchants sale`).
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Sequence

from smart.domain.text import AR_FOLD

AMOUNT_COLUMN_PRIORITY = ("amount", "total_amount", "net_amount")
MILL_KEYWORDS = ("mill", "مطحن")


def is_mill_name(*values: str | None) -> bool:
    """True when any provided name contains `mill` (case-insensitive) or `مطحن`."""
    for value in values:
        if not value:
            continue
        text = str(value).strip()
        if not text:
            continue
        lowered = text.lower()
        if "mill" in lowered or "مطحن" in text:
            return True
    return False


def normalize_gov_key(value: str | None) -> str:
    """Normalize Arabic/English governorate names across Mills and Merchants tables."""
    text = str(value or "").strip().lower().translate(AR_FOLD)
    text = text.replace("محافظه", "").replace("مرسي", "").replace("مرسى", "")
    text = re.sub(r"[\s_\-]+", "", text)
    aliases = {
        "cario": "القاهره",
        "cairo": "القاهره",
        "menufia": "المنوفيه",
        "monfya": "المنوفيه",
        "menoufia": "المنوفيه",
        "october": "الجيزه",
        "alex": "الاسكندريه",
        "alexandria": "الاسكندريه",
        "luxor": "الاقصر",
        "aswan": "اسوان",
        "matrouh": "مطروح",
        "marsamatrouh": "مطروح",
    }
    return aliases.get(text, text)


def summarize_mill_payments(rows: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Aggregate per-mill transaction rows and return `(sorted_rows, totals)`.

    Expected keys on each input row: `merchant_id`, `name`, `termid`, `gov`,
    `op_type` (optional), `tx_count`, `total_amount`.
    """
    grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        mid = row["merchant_id"]
        termid = str(row["termid"] or "").strip()
        name = str(row["name"] or "").strip() or termid or "—"
        gov = str(row["gov"] or "").strip()
        op_type = str(row["op_type"] or "").strip() if "op_type" in row.keys() else ""
        key = ("m", int(mid)) if mid is not None else ("t", termid, name.lower())
        item = grouped.get(key)
        if item is None:
            item = {
                "merchant_id": int(mid) if mid is not None else None,
                "name": name,
                "termid": termid,
                "gov": gov,
                "types": set(),
                "termids": set(),
                "tx_count": 0,
                "total_amount": 0.0,
            }
            grouped[key] = item
        if not item["gov"] and gov:
            item["gov"] = gov
        if op_type:
            item["types"].add(op_type)
        if termid:
            item["termids"].add(termid)
        item["tx_count"] += int(row["tx_count"] or 0)
        item["total_amount"] += float(row["total_amount"] or 0.0)

    out: list[dict[str, Any]] = []
    for item in grouped.values():
        out.append(
            {
                "merchant_id": item["merchant_id"],
                "name": item["name"],
                "termid": ", ".join(sorted(item["termids"])),
                "gov": item["gov"],
                "types": ",".join(sorted(item["types"])),
                "tx_count": item["tx_count"],
                "total_amount": round(item["total_amount"], 2),
            }
        )
    out.sort(key=lambda r: (-r["total_amount"], -r["tx_count"], r["name"]))
    totals = {
        "count": len(out),
        "tx_count": sum(r["tx_count"] for r in out),
        "total_amount": round(sum(r["total_amount"] for r in out), 2),
    }
    return out, totals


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
