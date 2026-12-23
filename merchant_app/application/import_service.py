from collections import defaultdict
import sqlite3

from merchant_app.domain.normalization import (
    digits, gov_norm, key_type_of, nh, nz, s, to_amount, to_date,
)
from merchant_app.infrastructure.repositories.merchant_repository import (
    MIndex, finish_batch, new_batch, relink, save_merchant, upsert_key,
)

SYN = {
    "governorate": ["المحافظة"],
    "name_ar": ["اسم التاجر/القانونى", "اسم العميل", "اسم التاجر"],
    "name_en": ["اسم التاجر/القانونى انجليزى", "merchant name"],
    "alt_name": ["damen entity name"],
    "manager": ["اسم المسئول"],
    "activity": ["نوع النشاط"],
    "service": ["الخدمة المقدمة", "نوع التعاقد"],
    "replacement_code": ["كود تاجر الاستبدال/كود المخبز/كود المحطة", "كود تاجر الاستبدال"],
    "machine_code": ["كود الماكينة"],
    "address": ["العنوان"],
    "machine_type": ["نوع الماكينة"],
    "machine_serial": ["مسلسل الماكينة", "serial number"],
    "phone": ["رقم الهاتف", "mobile no"],
    "commercial_reg": ["السجل التجاري"],
    "tax_card": ["البطاقة الضريبية"],
    "license": ["الرخصة"],
    "national_id": ["الرقم القومي", "national id"],
    "email": ["البريد الالكترونى"],
    "iban": ["رقم الحساب البنكي iban"],
    "bank": ["البنك"],
    "contract_date": ["تاريخ التعاقد"],
    "guarantor_code": ["كود ضامن"],
    "mid_card": ["merchant id قبول بطاقات"],
    "contract_status": ["الموقف الحالى للتعاقد"],
    "notes": ["ملاحظات"],
    "mcc": ["mcc"],
    "rate": ["نسبه", "نسبة"],
    "tid_cash": ["tid cash", "damen tid"],
    "mid_cash": ["mid cash", "smart mid"],
    "tid_sale": ["tid sale", "acceptance tid"],
    "mid_sale": ["mid sale", "bm mid"],
}
LOOKUP = {nh(x): c for c, xs in SYN.items() for x in xs}
TX_COLS = [
    "service_type", "mask_pan", "msgtype", "acceptorname",
    "amount", "total_amount", "fees", "net_amount",
    "refnum", "respcode", "trandate", "entityid", "termid",
    "local_time", "local_date", "address1",
]


def analyse_sheet(ws):
    rows = list(ws.iter_rows(values_only=True))
    best = None
    for i in range(min(15, len(rows))):
        hs = [nh(c) for c in rows[i]]
        hits = sum(1 for h in hs if h in LOOKUP)
        txh = sum(1 for h in hs if h in TX_COLS)
        score = max(hits, txh)
        if best is None or score > best[0]:
            best = (score, i, hits, txh)
    if not best or best[0] < 4:
        return None
    _, i, hits, txh = best
    headers = [s(c) for c in rows[i]]
    mapping = {}
    if txh >= 6:
        for j, c in enumerate(rows[i]):
            h = nh(c)
            if h in TX_COLS and h not in mapping:
                mapping[h] = j
    else:
        for j, c in enumerate(rows[i]):
            h = nh(c)
            if h in LOOKUP and LOOKUP[h] not in mapping:
                mapping[LOOKUP[h]] = j
    return rows, i, mapping, headers, txh, hits


def detect(filename, wb):
    found = [a for a in (analyse_sheet(ws) for ws in wb.worksheets) if a]
    if not found:
        return None, None
    for a in found:
        if a[4] >= 6:
            return "transactions", a
    for a in found:
        if any(k in a[2] for k in ("tid_cash", "tid_sale", "mid_cash", "mid_sale")):
            return "response", a
    return "request", found[0]


def raw_row(headers, row) -> dict:
    d = {}
    for j, h in enumerate(headers):
        if j >= len(row):
            break
        val = s(row[j])
        if val == "" or (not h and not val):
            continue
        key = h or f"col{j+1}"
        if key in d:
            key = f"{key} ({j+1})"
        d[key] = val
    return d


def clean_fields(mp: dict, row) -> dict:
    f = {}
    for c, j in mp.items():
        v = row[j] if j < len(row) else None
        if c == "national_id":
            d = digits(v)
            f[c] = d if len(d) >= 8 and set(d) != {"0"} else ""
        elif c == "governorate":
            f[c] = gov_norm(v)
        elif c == "machine_serial":
            f[c] = nz(v).upper()
        elif c == "phone":
            d = digits(v)
            if len(d) == 10 and d.startswith("1"):
                d = "0" + d
            f[c] = "" if set(d) <= {"0"} else d
        elif c == "iban":
            f[c] = s(v).replace(" ", "").upper()
        elif c == "contract_date":
            f[c] = to_date(v)
        elif c in ("replacement_code", "machine_code", "commercial_reg", "tax_card", "license", "mid_card", "guarantor_code"):
            f[c] = nz(v)
        elif c in ("tid_cash", "tid_sale"):
            f[c] = s(v).upper().replace(" ", "")
        elif c in ("mid_cash", "mid_sale"):
            d = digits(v)
            f[c] = "" if set(d) <= {"0"} else d
        else:
            f[c] = s(v)
    return f


def _extract_amount(g_, row) -> float:
    for col in ("amount", "total_amount", "net_amount"):
        val = g_(row, col)
        if val not in (None, ""):
            return to_amount(val)
    return 0.0


def process_request(conn, filename: str, info):
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "request", filename)
    idx = MIndex(conn)
    st = defaultdict(int)
    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row):
            continue
        f = clean_fields(mp, row)
        if not (f.get("name_ar") or f.get("name_en")):
            st["skipped"] += 1
            continue
        st["total"] += 1
        _, status = save_merchant(conn, idx, f, "request", bid, raw_row(headers, row))
        st["new" if status == "new" else "updated"] += 1
    relink(conn)
    finish_batch(conn, bid, rows_total=st["total"], rows_new=st["new"], rows_updated=st["updated"], rows_skipped=st["skipped"])
    return dict(kind="request", filename=filename, total=st["total"], new=st["new"], updated=st["updated"], skipped=st["skipped"], extra="")


def process_response(conn, filename: str, info):
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "response", filename)
    idx = MIndex(conn)
    st = defaultdict(int)
    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row):
            continue
        f = clean_fields(mp, row)
        pairs = []
        for t, m, d in (("tid_cash", "mid_cash", "CICO"), ("tid_sale", "mid_sale", "PSP")):
            tid, mid = f.get(t, ""), f.get(m, "")
            if tid or mid:
                pairs.append((key_type_of(tid, d), tid, mid))
        if not pairs:
            st["skipped"] += 1
            continue
        st["total"] += 1
        mid_, status = save_merchant(conn, idx, f, "response", bid, raw_row(headers, row))
        st["linked" if status == "linked" else ("new" if status == "new" else "updated")] += 1
        for kt, tid, mid in pairs:
            st["keys"] += upsert_key(conn, mid_, kt, tid, mid, bid)
    relink(conn)
    finish_batch(
        conn, bid,
        rows_total=st["total"], rows_new=st["new"], rows_updated=st["updated"] + st["linked"],
        rows_skipped=st["skipped"], details=f"linked={st['linked']}, keys={st['keys']}",
    )
    return dict(
        kind="response", filename=filename, total=st["total"], new=st["new"],
        updated=st["updated"] + st["linked"], skipped=st["skipped"],
        extra=f"مربوط بطلب سابق: {st['linked']} | بدون طلب (أُنشئ كتاجر جديد): {st['new']} | مفاتيح مضافة: {st['keys']}",
    )


def _find_matching_tx(conn, refnum: str, termid: str, local_date: str, local_time: str):
    rows = conn.execute(
        "SELECT id, amount, local_time, entityid FROM mch_transactions "
        "WHERE termid=? AND local_date=? AND (refnum=? OR LTRIM(refnum,'0')=LTRIM(?,'0')) "
        "ORDER BY CASE WHEN local_time=? THEN 0 ELSE 1 END, CASE WHEN COALESCE(amount,0)=0 THEN 0 ELSE 1 END, id",
        (termid, local_date, refnum, refnum, local_time),
    ).fetchall()
    return rows


def process_transactions(conn, filename: str, info):
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "transactions", filename)
    inserted = 0
    updated = 0
    skipped = 0
    total = 0
    g_ = lambda row, c: row[mp[c]] if c in mp and mp[c] < len(row) else None

    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row):
            continue
        total += 1
        stype = s(g_(row, "service_type"))
        termid = s(g_(row, "termid")).upper()
        sl = stype.lower()
        if sl in ("cash in", "cash out"):
            op = "CICO"
        elif sl == "sale":
            op = "PSP"
        else:
            op = "CICO" if termid.startswith("H") else ("PSP" if termid.startswith("SM") else "OTHER")

        mask_pan = s(g_(row, "mask_pan"))
        msgtype = s(g_(row, "msgtype"))
        acceptor_name = s(g_(row, "acceptorname"))
        amount = _extract_amount(g_, row)
        refnum = s(g_(row, "refnum"))
        respcode = s(g_(row, "respcode"))
        trandate = to_date(g_(row, "trandate"))
        entityid = s(g_(row, "entityid"))
        local_time = s(g_(row, "local_time"))
        local_date = to_date(g_(row, "local_date")) or trandate
        address1 = s(g_(row, "address1"))

        matches = _find_matching_tx(conn, refnum, termid, local_date, local_time)
        zero_rows = [r for r in matches if (r["amount"] or 0.0) == 0.0]
        exact_amount_rows = [r for r in matches if (r["amount"] or 0.0) == amount]

        if zero_rows and amount != 0.0:
            target = zero_rows[0]
            if exact_amount_rows:
                # Another row already holds the real amount; remove the stale zero duplicate
                conn.execute("DELETE FROM mch_transactions WHERE id=?", (target["id"],))
                conn.execute(
                    "UPDATE mch_transactions SET batch_id=?, entityid=COALESCE(NULLIF(?, ''), entityid), "
                    "acceptor_name=COALESCE(NULLIF(?, ''), acceptor_name), "
                    "service_type=COALESCE(NULLIF(?, ''), service_type) WHERE id=?",
                    (bid, entityid, acceptor_name, stype, exact_amount_rows[0]["id"]),
                )
                updated += 1
            else:
                try:
                    conn.execute(
                        "UPDATE mch_transactions SET amount=?, batch_id=?, "
                        "entityid=COALESCE(NULLIF(?, ''), entityid), "
                        "acceptor_name=COALESCE(NULLIF(?, ''), acceptor_name), "
                        "service_type=COALESCE(NULLIF(?, ''), service_type) WHERE id=?",
                        (amount, bid, entityid, acceptor_name, stype, target["id"]),
                    )
                    updated += 1
                except sqlite3.IntegrityError:
                    conn.execute("DELETE FROM mch_transactions WHERE id=?", (target["id"],))
                    skipped += 1
            continue

        if exact_amount_rows:
            conn.execute(
                "UPDATE mch_transactions SET entityid=COALESCE(NULLIF(?, ''), entityid), "
                "acceptor_name=COALESCE(NULLIF(?, ''), acceptor_name), "
                "service_type=COALESCE(NULLIF(?, ''), service_type) WHERE id=?",
                (entityid, acceptor_name, stype, exact_amount_rows[0]["id"]),
            )
            skipped += 1
            continue

        cur = conn.execute(
            "INSERT OR IGNORE INTO mch_transactions(batch_id,op_type,service_type,mask_pan,msgtype,"
            "acceptor_name,amount,refnum,respcode,trandate,entityid,termid,local_time,local_date,address1) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bid, op, stype, mask_pan, msgtype, acceptor_name, amount, refnum, respcode,
             trandate, entityid, termid, local_time, local_date, address1),
        )
        if cur.rowcount == 1:
            inserted += 1
        else:
            skipped += 1

    relink(conn, only_unlinked=False)
    linked = conn.execute("SELECT COUNT(*) FROM mch_transactions WHERE batch_id=? AND merchant_id IS NOT NULL", (bid,)).fetchone()[0]
    finish_batch(
        conn, bid,
        rows_total=total,
        rows_new=inserted,
        rows_updated=updated,
        rows_skipped=skipped,
        details=f"linked={linked}, updated_amount={updated}",
    )
    return dict(
        kind="transactions", filename=filename, total=total, new=inserted, updated=updated,
        skipped=skipped,
        extra=f"مربوطة بتاجر: {linked} | غير مربوطة: {max(0, total - inserted - updated - skipped)} | تم تحديث المبلغ: {updated} | مكررة بدون تغيير: {skipped}",
    )


PROCESSORS = {
    "request": process_request,
    "response": process_response,
    "transactions": process_transactions,
}
