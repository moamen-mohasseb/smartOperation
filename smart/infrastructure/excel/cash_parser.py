"""Read SMART Petty Cash Excel using only Python's standard library.

Never evaluate spreadsheet formulas; use saved values from the workbook.
"""
from __future__ import annotations

import hashlib
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta

N = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
COLS = {
    "G": "بنزين وزيوت",
    "H": "بنزين - التأمين الصحي",
    "I": "بنزين - الخبز",
    "J": "صيانة سيارة",
    "K": "بوفيه",
    "L": "نظافة",
    "M": "مرافق وكهرباء ومياه وغاز",
    "N": "مستلزمات مكتبية - تموين",
    "O": "مستلزمات مكتبية - تأمين صحي",
    "P": "مستلزمات مكتبية - خبز",
    "Q": "بريد",
    "R": "نقل ومشال - تموين",
    "S": "نقل ومشال - تأمين صحي",
    "T": "نقل ومشال - خبز",
    "U": "انتقالات - تموين",
    "V": "انتقالات - تأمين صحي",
    "W": "انتقالات - خبز",
    "X": "صيانة المكتب",
    "Y": "جراج ونظافة السيارة",
    "Z": "مصروفات أخرى",
    "AA": "بيان مصروفات أخرى",
    "AB": "مصروفات أخرى إضافية",
    "AC": "مصروفات أخرى إضافية",
}


def num(v) -> float:
    if v is None or str(v).strip() == "":
        return 0.0
    try:
        return round(float(str(v).replace(",", "")), 2)
    except (ValueError, TypeError):
        return 0.0


def read_sheet(data, number: int = 2) -> list[tuple[int, dict[str, str]]]:
    with zipfile.ZipFile(data) as z:
        names = z.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            shared = [
                "".join(t.text or "" for t in s.findall(".//m:t", N))
                for s in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", N)
            ]
        key = f"xl/worksheets/sheet{number}.xml"
        if key not in names:
            raise ValueError("Excel sheet not found")
        root = ET.fromstring(z.read(key))
        output: list[tuple[int, dict[str, str]]] = []
        for row in root.findall(".//m:sheetData/m:row", N):
            cells: dict[str, str] = {}
            for cell in row.findall("m:c", N):
                m = re.match(r"([A-Z]+)", cell.get("r", ""))
                if not m:
                    continue
                v = cell.find("m:v", N)
                inline = cell.find("m:is", N)
                val = v.text if v is not None else None
                if cell.get("t") == "s" and val is not None:
                    val = shared[int(val)]
                if inline is not None:
                    val = "".join(t.text or "" for t in inline.findall(".//m:t", N))
                if val is not None:
                    cells[m.group(1)] = val
            output.append((int(row.get("r")), cells))
        return output


def date_value(raw, year: int, month: int) -> tuple[str, str, str]:
    """Resolve ambiguous D/M vs M/D using the chosen accounting month."""
    raw = str(raw or "").strip()
    if not raw:
        return f"{year}-{month:02d}-01", "missing", "التاريخ غير موجود في المصدر"
    result = None
    quality = "exact"
    if re.match(r"^\d+(\.0)?$", raw) and 18000 < float(raw) < 80000:
        result = datetime(1899, 12, 30) + timedelta(days=int(float(raw)))
    else:
        pieces = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2}|\d{4})", raw)
        if pieces:
            a, b, y = map(int, pieces.groups())
            y = y + 2000 if y < 100 else y
            possible = []
            for day, mon in ((a, b), (b, a)):
                try:
                    possible.append(datetime(y, mon, day))
                except ValueError:
                    pass
            selected = next((x for x in possible if x.year == year and x.month == month), None)
            if selected:
                result = selected
                if (selected.day, selected.month) != (a, b):
                    quality = "corrected"
            elif possible:
                result = possible[0]
        if result is None:
            for pat in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
                try:
                    result = datetime.strptime(raw, pat)
                    break
                except ValueError:
                    pass
    if result is None:
        return f"{year}-{month:02d}-01", "unparsed", f"تاريخ غير مفهوم: {raw}"
    delta = abs((result.year * 12 + result.month) - (year * 12 + month))
    warn = []
    if delta > 1:
        warn.append("التاريخ خارج الفترة المحاسبية بأكثر من شهر")
    return result.date().isoformat(), quality, "؛ ".join(warn)


def parse_month(source, year: int, month: int, filename: str | None = None) -> dict:
    if not 2000 <= year <= 2100 or not 1 <= month <= 12:
        raise ValueError("Invalid year/month")
    filename = filename or (os.path.basename(source) if isinstance(source, (str, os.PathLike)) else "uploaded.xlsx")
    rows = read_sheet(source, 2)
    initial = next((num(v.get("D")) for _, v in rows if "رصيد اول" in str(v.get("C", ""))), None)
    if initial is None:
        raise ValueError("Opening balance row not found")
    transactions = []
    summary = None
    for index, c in rows:
        desc = str(c.get("C", "")).strip()
        if "الرصيد المتبقى" in desc:
            summary = num(c.get("E"))
            continue
        if index <= 6 or not desc or desc in ("اعداد", "اعتماد", "الإدارة المالية"):
            continue
        inc = num(c.get("E"))
        out = num(c.get("F"))
        if inc == 0 and out == 0:
            continue
        if inc and out and not c.get("A") and not c.get("B") and not desc:
            continue
        cat_parts = [
            {"column": col, "category": label, "amount": num(c.get(col))}
            for col, label in COLS.items()
            if col != "AA" and num(c.get(col)) != 0
        ]
        other = str(c.get("AA", "")).strip()
        category = "وارد نقدي" if inc > 0 else (cat_parts[0]["category"] if cat_parts else "مصروفات أخرى")
        if other and out > 0 and any(x["column"] in ("Z", "X", "AB", "AC") for x in cat_parts):
            category = "مصروفات أخرى"
        stamp, quality, warn = date_value(c.get("A"), year, month)
        if inc > 0 and out > 0:
            warn = (warn + "؛ " if warn else "") + "الوارد والمنصرف في نفس السطر"
        if cat_parts and out and abs(sum(x["amount"] for x in cat_parts) - out) > 0.01:
            warn = (warn + "؛ " if warn else "") + "تفصيل البنود لا يساوي المنصرف"
        transactions.append(
            dict(
                row=index,
                entry_date=stamp,
                raw_date=str(c.get("A", "")).strip(),
                date_quality=quality,
                description=desc,
                document_no=str(c.get("B", "")).strip(),
                cash_in=inc,
                cash_out=out,
                category=category,
                details=cat_parts,
                other_details=other,
                source_balance=c.get("D", ""),
                warning=warn,
                note="",
            )
        )
    amount_in = round(sum(t["cash_in"] for t in transactions), 2)
    amount_out = round(sum(t["cash_out"] for t in transactions), 2)
    computed = round(initial + amount_in - amount_out, 2)
    if isinstance(source, (str, os.PathLike)):
        with open(source, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
    else:
        digest = hashlib.sha256(source.getvalue()).hexdigest()
    return dict(
        year=year,
        month=month,
        source_file=filename,
        opening=initial,
        source_closing=summary,
        computed_closing=computed,
        cash_in=amount_in,
        cash_out=amount_out,
        transactions=transactions,
        hash=digest,
    )


def parse_details(source, filename: str | None = None) -> list[dict]:
    rows = read_sheet(source, 1)
    out = []
    for index, c in rows:
        if index <= 2 or not any(str(v).strip() for v in c.values()):
            continue
        out.append(
            dict(
                row=index,
                category=str(c.get("A", "")).strip(),
                raw_date=str(c.get("B", "")).strip(),
                amount=num(c.get("C")),
                received_by=str(c.get("D", "")).strip(),
                type=str(c.get("E", "")).strip(),
                note=str(c.get("F", "")).strip(),
                extra_amount=num(c.get("G")),
                extra_note=str(c.get("H", "")).strip(),
            )
        )
    return out
