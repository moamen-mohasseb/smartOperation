from collections import defaultdict
import json
import re
import sqlite3

from merchant_app.domain.normalization import (
    digits, gov_norm, key_type_of, nh, now_str, nz, s, to_amount, to_date,
)
from merchant_app.infrastructure.repositories.merchant_repository import (
    MERCH_FIELDS, MIndex, finish_batch, new_batch, relink, save_merchant, upsert_key,
)
from smart.infrastructure.db.mill_merchant_link_repo import link_mill_merchant

SYN = {
    "merchant_id": ["#", "id", "رقم التاجر", "معرف التاجر", "معرف التاجر (pk)"],
    "governorate": ["المحافظة"],
    "name_ar": ["اسم التاجر/القانونى", "اسم العميل", "اسم التاجر", "التاجر", "الاسم بالعربية", "التاجر (عربي)", "التاجر عربي"],
    "name_en": ["اسم التاجر/القانونى انجليزى", "merchant name", "الاسم الإنجليزي", "الاسم بالانجليزية", "merchant (english)", "merchant english"],
    "alt_name": ["damen entity name"],
    "manager": ["اسم المسئول"],
    "activity": ["نوع النشاط", "النشاط"],
    "service": ["الخدمة المقدمة", "نوع التعاقد", "الخدمة"],
    "replacement_code": ["كود تاجر الاستبدال/كود المخبز/كود المحطة", "كود تاجر الاستبدال"],
    "machine_code": ["كود الماكينة"],
    "address": ["العنوان"],
    "machine_type": ["نوع الماكينة"],
    "machine_serial": ["مسلسل الماكينة", "serial number"],
    "phone": ["رقم الهاتف", "mobile no", "الهاتف"],
    "commercial_reg": ["السجل التجاري"],
    "tax_card": ["البطاقة الضريبية"],
    "license": ["الرخصة"],
    "national_id": ["الرقم القومي", "national id"],
    "email": ["البريد الالكترونى"],
    "iban": ["رقم الحساب البنكي iban", "iban"],
    "bank": ["البنك"],
    "contract_date": ["تاريخ التعاقد"],
    "guarantor_code": ["كود ضامن"],
    "mid_card": ["merchant id قبول بطاقات"],
    "contract_status": ["الموقف الحالى للتعاقد"],
    "notes": ["ملاحظات"],
    "mcc": ["mcc"],
    "rate": ["نسبه", "نسبة"],
    "status_ar": ["الحالة"],
    "reject_reason": ["سبب الرفض"],
    "tid_cash": ["tid cash", "damen tid", "tid cico (h)", "tid cico (hh)", "tid cico", "cico (hh) مفاتيح", "مفاتيح cico (hh)", "cico (h) مفاتيح", "مفاتيح cico (h)", "مفاتيح cico"],
    "mid_cash": ["mid cash", "smart mid"],
    "tid_sale": ["tid sale", "acceptance tid", "tid psp (sm)", "tid psp", "psp (sm) مفاتيح", "مفاتيح psp (sm)", "مفاتيح psp"],
    "mid_sale": ["mid sale", "bm mid"],
    "mill_terminal_id": ["كود المطحن (fk)", "كود المطحن", "mill terminal id", "mill_terminal_id"],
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
        mp = a[2]
        profile_hits = sum(1 for k in mp if k in MERCH_FIELDS)
        if "merchant_id" in mp and profile_hits >= 2:
            return "merchants_export", a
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


def process_merchants_export(conn, filename: str, info, changed_by: str = ""):
    """Update existing merchants (and insert missing IDs) from an exported `merchants.xlsx` file.

    Matches strictly by merchant PK (`#` / `merchant_id`):
    - Existing IDs: updates only non-empty fields present in the sheet that
      actually differ from the database, and logs every edit in `mch_edit_log`.
    - Missing IDs (with a name): inserts them with their exact exported `id` so
      data pulled from another server stays aligned.
    - Also safely adds new CICO/PSP TIDs (without stealing another merchant's
      keys) and links valid `mill_terminal_id` values.
    """
    rows, hi, mp, headers, _, _ = info
    bid = new_batch(conn, "merchants_export", filename)
    st = defaultdict(int)
    needs_relink = False
    ts = now_str()
    has_mills_table = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mills_profile'").fetchone()
        is not None
    )
    editable_cols = [c for c in MERCH_FIELDS if c in mp]
    g_raw = lambda row, c: row[mp[c]] if c in mp and mp[c] < len(row) else None

    for row in rows[hi + 1:]:
        if not any(c not in (None, "") for c in row):
            continue
        id_digits = digits(g_raw(row, "merchant_id"))
        if not id_digits:
            st["skipped"] += 1
            continue
        mid = int(id_digits)
        st["total"] += 1
        f = clean_fields(mp, row)
        old = conn.execute("SELECT * FROM mch_merchants WHERE id=?", (mid,)).fetchone()
        row_inserted = False
        row_modified = False

        if old is None:
            if not (f.get("name_ar") or f.get("name_en")):
                st["skipped"] += 1
                continue
            status_text = s(g_raw(row, "status_ar")) if "status_ar" in mp else ""
            is_rejected = 1 if status_text == "تم رفض الطلب" else 0
            reject_reason = s(g_raw(row, "reject_reason")) if ("reject_reason" in mp and is_rejected) else ""
            cols = ["id"] + MERCH_FIELDS + [
                "rejected", "reject_reason", "rejected_at",
                "has_request", "has_response", "request_batch_id", "response_batch_id",
                "raw_request", "created_at", "updated_at",
            ]
            vals = [mid] + [f.get(c, "") or None for c in MERCH_FIELDS] + [
                is_rejected,
                reject_reason or None,
                ts if is_rejected else None,
                1,
                1 if status_text == "تم الرد" else 0,
                bid,
                None,
                json.dumps(raw_row(headers, row), ensure_ascii=False),
                ts,
                ts,
            ]
            conn.execute(
                f"INSERT INTO mch_merchants({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                vals,
            )
            st["new"] += 1
            row_inserted = True
            needs_relink = True
        else:
            changes = []
            gov_changed = False
            for col in editable_cols:
                nv = f.get(col, "")
                if not nv:
                    continue
                ov = s(old[col])
                if col == "governorate":
                    ov = gov_norm(ov) or ov
                if col == "iban":
                    ov = ov.replace(" ", "").upper()
                if col == "machine_serial":
                    ov = ov.upper()
                if nv != ov:
                    changes.append((col, old[col] or "", nv))
                    if col == "governorate":
                        gov_changed = True

            # Update reject_reason only if the merchant is already rejected
            if "reject_reason" in mp and old["rejected"]:
                new_rr = s(g_raw(row, "reject_reason"))
                old_rr = s(old["reject_reason"])
                if new_rr and new_rr != old_rr:
                    changes.append(("reject_reason", old["reject_reason"] or "", new_rr))

            if changes:
                sets = ", ".join(f"{col}=?" for col, _, _ in changes)
                conn.execute(
                    f"UPDATE mch_merchants SET {sets}, updated_at=? WHERE id=?",
                    [nv for _, _, nv in changes] + [ts, mid],
                )
                for col, ov, nv in changes:
                    conn.execute(
                        "INSERT INTO mch_edit_log(merchant_id,field,old_value,new_value,changed_by,changed_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (mid, col, ov, nv, changed_by, ts),
                    )
                st["fields"] += len(changes)
                row_modified = True
                if gov_changed:
                    new_gov = dict((c, nv) for c, _, nv in changes)["governorate"]
                    conn.execute("UPDATE mch_transactions SET gov=? WHERE merchant_id=?", (new_gov, mid))
                    needs_relink = True

        # Add any new TID keys listed in space/comma-separated TID columns
        added_key_this_row = 0
        for col, ktype, prefix in (("tid_cash", "CICO", "H"), ("tid_sale", "PSP", "SM")):
            if col not in mp:
                continue
            raw_tids = s(g_raw(row, col)).upper()
            if not raw_tids:
                continue
            for tid in [t for t in re.split(r"[\s,;]+", raw_tids) if t]:
                if not tid.startswith(prefix):
                    st["bad_keys"] += 1
                    continue
                owner = conn.execute(
                    "SELECT merchant_id FROM mch_merchant_keys WHERE tid=? AND merchant_id<>?",
                    (tid, mid),
                ).fetchone()
                if owner:
                    st["bad_keys"] += 1
                    continue
                added = upsert_key(conn, mid, ktype, tid, None, bid)
                added_key_this_row += added
        if added_key_this_row:
            conn.execute(
                "UPDATE mch_merchants SET has_response=1, rejected=0, reject_reason=NULL, rejected_at=NULL, updated_at=? "
                "WHERE id=?",
                (ts, mid),
            )
            st["keys"] += added_key_this_row
            needs_relink = True
            row_modified = True

        # Link any valid mill_terminal_id listed in the exported file
        if "mill_terminal_id" in mp:
            raw_mills = s(g_raw(row, "mill_terminal_id")).upper()
            if raw_mills:
                for m_tid in [t for t in re.split(r"[\s,;]+", raw_mills) if t]:
                    if not has_mills_table or not conn.execute(
                        "SELECT 1 FROM mills_profile WHERE terminal_id=?", (m_tid,)
                    ).fetchone():
                        st["bad_mills"] += 1
                        continue
                    if link_mill_merchant(conn, m_tid, mid, note="تحديث من ملف التصدير", created_by=changed_by):
                        st["mills_linked"] += 1
                        row_modified = True

        if row_inserted:
            continue
        if row_modified:
            st["updated"] += 1
        else:
            st["skipped"] += 1

    if needs_relink:
        relink(conn)

    parts = [
        f"جديد (مضاف): {st['new']}",
        f"تعديل حقول: {st['fields']}",
        f"بدون تغيير: {st['skipped']}",
    ]
    if st["keys"]:
        parts.append(f"مفاتيح مضافة: {st['keys']}")
    if st["bad_keys"]:
        parts.append(f"مفاتيح مرفوضة/لتاجر آخر: {st['bad_keys']}")
    if st["mills_linked"]:
        parts.append(f"مطاحن مربوطة: {st['mills_linked']}")
    if st["bad_mills"]:
        parts.append(f"مطاحن غير مسجلة: {st['bad_mills']}")
    extra = " | ".join(parts)

    finish_batch(
        conn,
        bid,
        rows_total=st["total"],
        rows_new=st["new"],
        rows_updated=st["updated"],
        rows_skipped=st["skipped"],
        details=extra,
    )
    return dict(
        kind="merchants_export",
        filename=filename,
        total=st["total"],
        new=st["new"],
        updated=st["updated"],
        skipped=st["skipped"],
        extra=extra,
    )


PROCESSORS = {
    "request": process_request,
    "response": process_response,
    "merchants_export": process_merchants_export,
    "transactions": process_transactions,
}
