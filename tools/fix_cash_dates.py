"""Standalone CLI tool to fix unambiguous D/M vs M/D imported cash dates.

Extracted from `cash_routes.setup()` so server startup never mutates historical
records silently. Defaults to `--dry-run`.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from smart.infrastructure.db.sqlite_uow import open_sqlite
from smart.infrastructure.excel.cash_parser import date_value

DATE_LABELS = (
    "السنة لا تطابق سنة الملف",
    "الشهر لا تطابق شهر الملف",
    "الشهر لا يطابق شهر الملف",
    "التاريخ خارج الفترة المحاسبية",
)


def find_date_fixes(conn) -> list[tuple[int, str, str, str]]:
    fixes: list[tuple[int, str, str, str]] = []
    rows = conn.execute(
        """SELECT e.id, e.entry_date, e.raw_date, e.date_quality, e.warning, m.year, m.month
           FROM cash_entries e JOIN cash_months m ON m.id = e.month_id
           WHERE e.raw_date <> '' AND e.source_row IS NOT NULL"""
    ).fetchall()
    for rec in rows:
        corrected, quality, _ = date_value(rec["raw_date"], rec["year"], rec["month"])
        if quality != "corrected" or corrected == rec["entry_date"] or rec["date_quality"] == "corrected":
            continue
        parts = rec["raw_date"].replace("-", "/").split("/")
        if len(parts) != 3:
            continue
        try:
            old_day, old_month = map(int, parts[:2])
            old_year = int(parts[2])
            old_year += 2000 if old_year < 100 else 0
            if date(old_year, old_month, old_day).isoformat() != rec["entry_date"]:
                continue
        except ValueError:
            continue
        cleaned = "؛ ".join(
            part.strip()
            for part in str(rec["warning"] or "").split("؛")
            if part.strip() and not any(part.strip().startswith(label) for label in DATE_LABELS)
        )
        fixes.append((int(rec["id"]), str(rec["entry_date"]), corrected, cleaned))
    return fixes


def main() -> int:
    parser = argparse.ArgumentParser(description="Fix unambiguous D/M vs M/D cash_entries dates.")
    parser.add_argument("--db", default=str(ROOT / "smart.db"), help="Path to smart.db")
    parser.add_argument("--apply", action="store_true", help="Write fixes to DB (default is dry-run)")
    args = parser.parse_args()

    conn = open_sqlite(args.db)
    try:
        fixes = find_date_fixes(conn)
        print(f"Found {len(fixes)} candidate date fix(es).")
        for entry_id, old_date, new_date, _ in fixes[:25]:
            print(f"  #{entry_id}: {old_date} -> {new_date}")
        if args.apply and fixes:
            for entry_id, old_date, new_date, cleaned_warn in fixes:
                conn.execute(
                    "UPDATE cash_entries SET entry_date=?, date_quality='corrected', warning=? WHERE id=?",
                    (new_date, cleaned_warn, entry_id),
                )
                conn.execute(
                    "INSERT INTO cash_audit(action, record_id, old_value, new_value) VALUES(?, ?, ?, ?)",
                    ("auto_date_fix", entry_id, old_date, new_date),
                )
            conn.commit()
            print("Applied all fixes and recorded cash_audit entries.")
        elif fixes:
            print("Dry-run only. Re-run with --apply to commit changes.")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
